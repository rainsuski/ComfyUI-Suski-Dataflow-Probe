"""
core/ast_tracer.py
DAG 拓扑反向血统追踪核心引擎。
"""

from __future__ import annotations

import logging
import sys
from collections import defaultdict
from typing import Any, Dict, List, Optional, Set, Union

from .cache_accessor import RuntimeCacheAccessor
from .conflict_resolver import ConflictResolver
from .scope_manager import LineageScopeManager

logger = logging.getLogger("ComfyUI-DataflowProbe")


class DataflowASTTracer:
    PRIMITIVE_CLASS_TYPES: Set[str] = {
        "primitiveint",
        "primitivefloat",
        "primitivestring",
        "primitivestringmultiline",
        "primitivenode",
    }

    CANONICAL_TARGET_MAP: Dict[str, str] = {
        "model_name": "unet_name",
        "unet_name": "unet_name",
        "ckpt_name": "ckpt_name",
        "clip_name": "clip_name",
        "clip_name1": "clip_name",
        "clip_name2": "clip_name",
        "lora_name": "lora_name",
        "loras": "loras",
    }

    def _resolve_switch_state(
        self, switch_val: Any, visited: Optional[Set[str]] = None
    ) -> Optional[bool]:
        """解析 ComfySwitchNode 的布尔条件值（字面量 -> 运行时缓存 -> 静态布尔/透传节点）。"""
        if isinstance(switch_val, bool):
            return switch_val
        if isinstance(switch_val, int):
            return bool(switch_val)

        if not (isinstance(switch_val, (list, tuple)) and len(switch_val) == 2):
            return None

        sw_id = str(switch_val[0])
        sw_slot_raw = switch_val[1]
        if sw_id not in self.prompt:
            return None

        if isinstance(sw_slot_raw, int) and not isinstance(sw_slot_raw, bool):
            sw_slot = sw_slot_raw
        elif isinstance(sw_slot_raw, str) and sw_slot_raw.isdigit():
            sw_slot = int(sw_slot_raw)
        else:
            return None

        # 1. 优先读取运行时缓存
        hit, runtime_val = RuntimeCacheAccessor.resolve_dynamic_output(
            upstream_node_id=sw_id,
            slot_index=sw_slot,
            mock_cache=self.mock_cache,
        )
        if hit:
            if isinstance(runtime_val, bool):
                return runtime_val
            if isinstance(runtime_val, int):
                return bool(runtime_val)

        # 2. 静态兜底：仅追溯纯布尔源节点与 Reroute 透传节点（避免误穿过 NOT 等逻辑运算）
        if visited is None:
            visited = set()
        if sw_id in visited:
            return None
        visited.add(sw_id)

        sw_node = self.prompt.get(sw_id, {})
        sw_class = str(sw_node.get("class_type", "")).strip().lower()
        sw_inputs = sw_node.get("inputs", {})
        if not isinstance(sw_inputs, dict):
            return None

        if sw_class in {"primitiveboolean", "primitivenode", "boolean"}:
            for key in ("value", "boolean", "bool"):
                if key in sw_inputs:
                    return self._resolve_switch_state(sw_inputs[key], visited)
        elif sw_class in {"reroute", "rerouteprimitive"} and len(sw_inputs) == 1:
            only_val = next(iter(sw_inputs.values()))
            return self._resolve_switch_state(only_val, visited)

        return None

    def __init__(
        self,
        prompt: Dict[str, Any],
        sniff_keys: Union[List[str], str],
        scope_manager: LineageScopeManager,
        conflict_strategy: str = "Last",
        strategy_index: int = 0,
        mock_cache: Optional[Dict[str, List[Any]]] = None,
    ):
        self.prompt = prompt or {}
        if isinstance(sniff_keys, str):
            from ..utils.parser import parse_multiline_list

            self.sniff_keys = [k.lower() for k in parse_multiline_list(sniff_keys)]
        else:
            self.sniff_keys = [k.strip().lower() for k in sniff_keys if k and k.strip()]

        for alias_k, canonical_k in self.CANONICAL_TARGET_MAP.items():
            if canonical_k in self.sniff_keys and alias_k not in self.sniff_keys:
                self.sniff_keys.append(alias_k)

        self.scope_manager = scope_manager
        self.conflict_strategy = conflict_strategy
        self.strategy_index = strategy_index
        self.mock_cache = mock_cache
        self.visited_nodes: Set[str] = set()

    def trace_lineage(self, start_node_id: str) -> Dict[str, Any]:
        self.visited_nodes.clear()
        collected_values: Dict[str, List[Any]] = defaultdict(list)

        self._traverse_node(
            node_id=str(start_node_id),
            current_scope=None,
            is_model_branch=False,
            inherited_slot_name=None,
            collected=collected_values,
            depth=0,
        )

        # 1. 正向与负向提示词去重自然拼接
        for prompt_key in ["positive_prompt", "negative_prompt"]:
            if prompt_key in collected_values and len(collected_values[prompt_key]) > 1:
                raw_segments = [
                    str(s).strip().rstrip(",").strip()
                    for s in reversed(collected_values[prompt_key])
                    if str(s).strip().rstrip(",").strip()
                ]
                unique_segments: List[str] = []
                for seg in raw_segments:
                    if seg not in unique_segments:
                        unique_segments.append(seg)
                if unique_segments:
                    collected_values[prompt_key] = [", ".join(unique_segments)]

        # 2. LoRA 列表保序去重
        if "loras" in collected_values and collected_values["loras"]:
            dedup_loras: List[Dict[str, Any]] = []
            seen_names: Set[str] = set()
            for lora_item in collected_values["loras"]:
                if isinstance(lora_item, dict):
                    name = lora_item.get("lora_name")
                    if name and name not in seen_names:
                        seen_names.add(name)
                        dedup_loras.append(lora_item)
            collected_values["loras"] = dedup_loras

        final_res = ConflictResolver.resolve(
            collected_values=collected_values,
            strategy=self.conflict_strategy,
            strategy_index=self.strategy_index,
        )

        logger.debug(
            f"[DataflowProbe] 回溯完成: 节点 [{start_node_id}] 提取到 {len(final_res)} 个有效参数"
        )
        return final_res

    def _resolve_node_class(self, class_type: str) -> Optional[type]:
        """动态获取当前运行时环境注册的节点类对象。"""
        nodes_mod = sys.modules.get("nodes")
        if nodes_mod and hasattr(nodes_mod, "NODE_CLASS_MAPPINGS"):
            return nodes_mod.NODE_CLASS_MAPPINGS.get(class_type)
        return None

    def _clean_lora_payload(self, raw_val: Any) -> Optional[List[Dict[str, Any]]]:
        """清洗各第三方 LoRA 节点的非标载荷（过滤禁用项与零权重项）。"""

        def _is_disabled(item: Dict[str, Any]) -> bool:
            return (
                item.get("active") is False
                or item.get("enabled") is False
                or item.get("on") is False
                or item.get("muted") is True
                or item.get("bypassed") is True
            )

        def _parse_strength(raw_s: Any) -> float:
            try:
                return float(raw_s)
            except Exception:
                return 1.0

        if isinstance(raw_val, dict):
            if _is_disabled(raw_val):
                return None
            name = raw_val.get("name") or raw_val.get("lora_name")
            strength = _parse_strength(raw_val.get("strength", 1.0))
            if name and strength != 0.0:
                return [{"lora_name": str(name), "strength": strength}]
            return None

        if not isinstance(raw_val, list):
            return None

        clean_loras: List[Dict[str, Any]] = []
        for item in raw_val:
            if isinstance(item, dict):
                if _is_disabled(item):
                    continue
                name = item.get("name") or item.get("lora_name")
                strength = _parse_strength(item.get("strength", 1.0))
                if name and strength != 0.0:
                    clean_loras.append({"lora_name": str(name), "strength": strength})
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                strength = _parse_strength(item[1])
                if item[0] and strength != 0.0:
                    clean_loras.append(
                        {"lora_name": str(item[0]), "strength": strength}
                    )

        return clean_loras if clean_loras else None

    def _traverse_node(
        self,
        node_id: str,
        current_scope: Optional[str],
        is_model_branch: bool,
        inherited_slot_name: Optional[str],
        collected: Dict[str, List[Any]],
        depth: int = 0,
        in_non_model_branch: bool = False,
        incoming_slot_idx: int = 0,
    ) -> None:
        if node_id in self.visited_nodes or node_id not in self.prompt:
            return

        self.visited_nodes.add(node_id)
        node_info = self.prompt[node_id]
        class_type = str(node_info.get("class_type", "Unknown")).strip()
        class_type_lower = class_type.lower()
        inputs: Dict[str, Any] = node_info.get("inputs", {})

        # 1. 协议自省判定
        node_cls = self._resolve_node_class(class_type)
        if node_cls and hasattr(node_cls, "get_probe_metadata"):
            hit, runtime_val = RuntimeCacheAccessor.resolve_dynamic_output(
                upstream_node_id=node_id,
                slot_index=incoming_slot_idx,
                mock_cache=self.mock_cache,
            )
            runtime_output = (
                runtime_val if (hit and isinstance(runtime_val, str)) else None
            )

            # runtime_output 未命中时，收集有效连线以便继续向上溯源（如 prepend_prompt / append_prompt）
            # 由于 trace_lineage 最终会 reversed()，先遍历后置连线，再写入自身结果，最后遍历前置连线
            def _collect_links(link_items: List[tuple]) -> None:
                for in_k, in_v in link_items:
                    if isinstance(in_v, (list, tuple)) and len(in_v) == 2:
                        cand_id, cand_slot = str(in_v[0]), in_v[1]
                        if cand_id in self.prompt and (
                            (
                                isinstance(cand_slot, int)
                                and not isinstance(cand_slot, bool)
                            )
                            or (isinstance(cand_slot, str) and cand_slot.isdigit())
                        ):
                            ck = str(in_k).strip().lower()
                            pass_inh = (
                                "text"
                                if ck
                                in {
                                    "prepend_prompt",
                                    "append_prompt",
                                    "prefix_prompt",
                                    "text",
                                    "prompt",
                                }
                                else inherited_slot_name
                            )
                            self._traverse_node(
                                node_id=cand_id,
                                current_scope=current_scope,
                                is_model_branch=is_model_branch,
                                inherited_slot_name=pass_inh,
                                collected=collected,
                                depth=depth + 1,
                                in_non_model_branch=in_non_model_branch,
                                incoming_slot_idx=int(cand_slot),
                            )

            prepend_links = []
            other_links = []
            if runtime_output is None:
                for in_k, in_v in inputs.items():
                    ck = str(in_k).strip().lower()
                    if ck in {"prepend_prompt", "prefix_prompt"}:
                        prepend_links.append((in_k, in_v))
                    else:
                        other_links.append((in_k, in_v))
                _collect_links(other_links)

            try:
                protocol_meta = node_cls.get_probe_metadata(
                    inputs=inputs, runtime_output=runtime_output
                )
                if isinstance(protocol_meta, dict):
                    for raw_k, val in protocol_meta.items():
                        mapped_k = self.scope_manager.transform_key_by_scope(
                            current_scope, raw_k, class_type
                        )
                        target_k = mapped_k if self._is_target_key(mapped_k) else raw_k
                        if (
                            target_k.strip().lower() in {"loras", "lora_name"}
                            and in_non_model_branch
                        ):
                            continue
                        if self._is_target_key(target_k):
                            if isinstance(val, list):
                                collected[target_k].extend(val)
                            elif val not in collected[target_k]:
                                collected[target_k].append(val)
            except Exception as err:
                logger.warning(
                    "Error executing get_probe_metadata for [%s]: %s",
                    class_type,
                    str(err),
                )

            if runtime_output is None and prepend_links:
                _collect_links(prepend_links)
            return

        # 2. 原生单 LoRA 加载节点处理（仅在非 clip/prompt 分支采集，并过滤 0 权重/禁用）
        if "loraloader" in class_type_lower and not in_non_model_branch:
            is_disabled = (
                inputs.get("active") is False
                or inputs.get("enabled") is False
                or inputs.get("on") is False
            )
            lora_name = inputs.get("lora_name")
            if not is_disabled and isinstance(lora_name, str) and lora_name.strip():
                try:
                    strength = float(inputs.get("strength_model", 1.0))
                except Exception:
                    strength = 1.0
                if strength != 0.0:
                    collected["loras"].append(
                        {"lora_name": lora_name.strip(), "strength": strength}
                    )

        # 2.5 惰性条件分支剪枝（ComfySwitchNode / ComfySoftSwitchNode）
        skip_input_keys: Set[str] = set()
        if class_type_lower in {"comfyswitchnode", "comfysoftswitchnode"}:
            has_on_true = "on_true" in inputs
            has_on_false = "on_false" in inputs
            skip_input_keys.add("switch")

            # ComfySoftSwitchNode 仅连接单侧时，无论 switch 真假都会透传该侧
            if not (
                class_type_lower == "comfysoftswitchnode"
                and (has_on_true ^ has_on_false)
            ):
                switch_state = self._resolve_switch_state(inputs.get("switch"))
                if switch_state is True:
                    skip_input_keys.add("on_false")
                elif switch_state is False:
                    skip_input_keys.add("on_true")
                else:
                    # 兜底：根据惰性执行缓存判定实际跑过的支路
                    cache = (
                        self.mock_cache
                        if self.mock_cache is not None
                        else RuntimeCacheAccessor.get_runtime_outputs_cache()
                    )
                    if cache and has_on_true and has_on_false:
                        t_conn, f_conn = inputs.get("on_true"), inputs.get("on_false")
                        t_hit = (
                            isinstance(t_conn, (list, tuple))
                            and len(t_conn) == 2
                            and str(t_conn[0]) in cache
                        )
                        f_hit = (
                            isinstance(f_conn, (list, tuple))
                            and len(f_conn) == 2
                            and str(f_conn[0]) in cache
                        )
                        if t_hit and not f_hit:
                            skip_input_keys.add("on_false")
                        elif f_hit and not t_hit:
                            skip_input_keys.add("on_true")

        # 3. 输入槽排序：确保 model/unet/lora_stack 优先于 positive/negative/clip/vae 遍历
        def _input_priority(kv: tuple) -> int:
            ck = str(kv[0]).strip().lower()
            if ck in {"model", "unet", "lora_stack", "loras", "lora"}:
                return 0
            if any(
                k in ck
                for k in [
                    "positive",
                    "pos_cond",
                    "positive_prompt",
                    "pos",
                    "negative",
                    "neg_cond",
                    "negative_prompt",
                    "neg",
                ]
            ) or ck in {"clip", "vae", "conditioning", "control_net"}:
                return 2
            return 1

        for input_key, input_val in sorted(inputs.items(), key=_input_priority):
            clean_input_key = input_key.strip().lower()
            if clean_input_key in skip_input_keys:
                continue

            next_scope = current_scope
            branch_is_model = is_model_branch
            branch_non_model = in_non_model_branch

            if any(
                k in clean_input_key
                for k in ["positive", "pos_cond", "positive_prompt", "pos"]
            ):
                next_scope = "positive"
                branch_is_model = False
                branch_non_model = True
            elif any(
                k in clean_input_key
                for k in ["negative", "neg_cond", "negative_prompt", "neg"]
            ):
                next_scope = "negative"
                branch_is_model = False
                branch_non_model = True
            elif clean_input_key in {"model", "unet"}:
                branch_is_model = True
                # 不重置 branch_non_model，避免从 clip 分支绕回 model 时误采 LoRA
            elif clean_input_key in {"clip", "vae", "conditioning", "control_net"}:
                branch_non_model = True

            # 严格判定连线指针 [upstream_node_id, slot_index]
            is_valid_link = False
            upstream_id = ""
            slot_idx = -1

            if isinstance(input_val, (list, tuple)) and len(input_val) == 2:
                candidate_id = str(input_val[0])
                candidate_slot = input_val[1]

                if candidate_id in self.prompt:
                    if isinstance(candidate_slot, int) and not isinstance(
                        candidate_slot, bool
                    ):
                        is_valid_link = True
                        upstream_id = candidate_id
                        slot_idx = candidate_slot
                    elif isinstance(candidate_slot, str) and candidate_slot.isdigit():
                        is_valid_link = True
                        upstream_id = candidate_id
                        slot_idx = int(candidate_slot)

            if is_valid_link:
                is_boundary = self.scope_manager.is_boundary_connection(clean_input_key)
                pass_scope = None if is_boundary else next_scope

                # 穿透读取动态输出
                hit, runtime_val = RuntimeCacheAccessor.resolve_dynamic_output(
                    upstream_node_id=upstream_id,
                    slot_index=slot_idx,
                    mock_cache=self.mock_cache,
                )

                if hit and isinstance(runtime_val, (str, int, float, bool)):
                    if not (branch_is_model and isinstance(runtime_val, str)):
                        effective_key = inherited_slot_name or input_key
                        mapped_key = self.scope_manager.transform_key_by_scope(
                            pass_scope, effective_key, class_type
                        )
                        if self._is_target_key(mapped_key):
                            collected[mapped_key].append(runtime_val)
                        elif self._is_target_key(effective_key):
                            collected[effective_key].append(runtime_val)

                if clean_input_key in self.sniff_keys:
                    pass_inherited = clean_input_key
                elif clean_input_key in {
                    "string_a",
                    "string_b",
                    "prefix_prompt",
                    "prepend_prompt",
                    "append_prompt",
                    "text",
                    "prompt",
                }:
                    pass_inherited = "text"
                else:
                    pass_inherited = inherited_slot_name

                self._traverse_node(
                    node_id=upstream_id,
                    current_scope=pass_scope,
                    is_model_branch=branch_is_model,
                    inherited_slot_name=pass_inherited,
                    collected=collected,
                    depth=depth + 1,
                    in_non_model_branch=branch_non_model,
                    incoming_slot_idx=slot_idx,
                )

            # 普通字面量处理
            elif isinstance(input_val, (int, float, str, bool)):
                if (
                    class_type_lower in self.PRIMITIVE_CLASS_TYPES
                    and inherited_slot_name
                ):
                    actual_key = inherited_slot_name
                elif clean_input_key in {
                    "orinalmessage",
                    "original_message",
                    "prefix_prompt",
                }:
                    actual_key = "text"
                else:
                    actual_key = input_key

                if branch_is_model and actual_key.lower() == "text":
                    continue

                mapped_key = self.scope_manager.transform_key_by_scope(
                    next_scope, actual_key, class_type
                )
                norm_key = self.scope_manager.normalize_key(actual_key, class_type)

                if isinstance(input_val, str) and not input_val.strip():
                    continue

                if self._is_target_key(mapped_key):
                    collected[mapped_key].append(input_val)
                elif self._is_target_key(norm_key):
                    collected[norm_key].append(input_val)
                elif self._is_target_key(actual_key):
                    collected[actual_key].append(input_val)

            # LoRA 列表或字典载荷处理
            elif clean_input_key in {"loras", "lora_stack", "lora"}:
                if not in_non_model_branch:
                    parsed_loras = self._clean_lora_payload(input_val)
                    if parsed_loras and (
                        self._is_target_key("loras") or self._is_target_key("lora_name")
                    ):
                        collected["loras"].extend(parsed_loras)

    def _is_target_key(self, key_name: str) -> bool:
        clean = key_name.strip().lower()
        if clean in self.sniff_keys:
            return True
        for target in self.sniff_keys:
            if clean == f"positive_{target}" or clean == f"negative_{target}":
                return True
        return False
