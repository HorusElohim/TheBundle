# Copyright 2026 HorusElohim
#
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""Keep a workflow's ComfyUI editor graph in step with the API prompt Studio submits.

The editor graph only matters for provenance and for opening a job in ComfyUI, so it is carried along only while every
difference from the library prompt is a changed widget value that can be located in the graph; anything else (a node
added, a link changed, a widget that cannot be located) drops the graph rather than ship one that shows other values.
"""

from __future__ import annotations

import copy
from typing import Any

# The mode ComfyUI's frontend keeps after a seed widget in `widgets_values`; the API export omits it.
CONTROL_AFTER_GENERATE = frozenset({"fixed", "increment", "decrement", "randomize"})
SUBGRAPH_INPUT_NODE = -10


def _by_id(nodes: list[dict]) -> dict[str, dict]:
    return {str(node.get("id")): node for node in nodes if isinstance(node, dict)}


def _widget_index(node: dict, api_inputs: dict[str, Any], name: str) -> int | None:
    """Position of input `name` in the node's `widgets_values`.

    The API export lists a node's widget inputs in widget order (linked widgets included) and its pure link inputs
    after them; a seed-like widget is followed in `widgets_values` by its control-after-generate mode.
    """
    values = node.get("widgets_values")
    if not isinstance(values, list):
        return None
    pure_links = {entry.get("name") for entry in node.get("inputs", []) if not entry.get("widget")}
    index = 0
    for key in api_inputs:
        if key in pure_links:
            continue
        if index >= len(values):
            return None
        if key == name:
            return index
        index += 1
        if (
            index < len(values)
            and values[index] in CONTROL_AFTER_GENERATE
            and isinstance(values[index - 1], int)
            and not isinstance(values[index - 1], bool)
        ):
            index += 1
    return None


def _named(node: dict, name: str) -> list[tuple[dict, str]]:
    """The by-name copy of widget `name` that recent frontends save in `widgets_values_named` and prefer on load."""
    named = node.get("widgets_values_named")
    return [(named, name)] if isinstance(named, dict) and name in named else []


def _subgraph_input_slot(subgraph: dict, node: dict, name: str) -> int | None:
    """The subgraph input feeding widget `name` of an inner node, if it is promoted to the subgraph's instance."""
    link_id = next((entry.get("link") for entry in node.get("inputs", []) if entry.get("name") == name), None)
    if link_id is None:
        return None
    links = subgraph.get("links", [])
    link = next((link for link in links if isinstance(link, dict) and link.get("id") == link_id), None)
    if link is None or link.get("origin_id") != SUBGRAPH_INPUT_NODE:
        return None
    return link.get("origin_slot")


def widget_slots(graph: dict, node_id: str, api_inputs: dict[str, Any], name: str) -> list[tuple[Any, Any]] | None:
    """Every place holding API input `name` of node `node_id` (`outer:inner` inside subgraphs), as (container, key).

    A widget is held in `widgets_values` and, in recent frontends, again by name in `widgets_values_named`; a widget
    promoted to a subgraph instance is held on the instance and on the inner node. Every copy is returned.
    """
    subgraphs = {subgraph.get("id"): subgraph for subgraph in graph.get("definitions", {}).get("subgraphs", [])}
    path = node_id.split(":")
    nodes, container, outer = _by_id(graph.get("nodes", [])), None, None
    for depth, part in enumerate(path):
        node = nodes.get(part)
        if node is None:
            return None
        if depth == len(path) - 1:
            break
        container, outer = subgraphs.get(node.get("type")), node
        if container is None:
            return None
        nodes = _by_id(container.get("nodes", []))
    index = _widget_index(node, api_inputs, name)
    inner: list[tuple[Any, Any]] = [] if index is None else [(node["widgets_values"], index), *_named(node, name)]
    slot = None if container is None else _subgraph_input_slot(container, node, name)
    promoted = outer.get("widgets_values") if outer is not None else None
    if container is None or outer is None or slot is None or not (isinstance(promoted, list) and promoted):
        return inner or None
    inputs = container.get("inputs", [])
    if len(promoted) != len(inputs):
        return None
    # ComfyUI shows the instance's value; an inner copy is kept in step only while it holds that value, not a stale one.
    return [(promoted, slot), *_named(outer, inputs[slot].get("name"))] + [
        (values, key) for values, key in inner if values[key] == promoted[slot]
    ]


def _same_structure(base: dict, prompt: dict) -> bool:
    """Same nodes, classes, input names and links: only literal values may differ."""
    if base.keys() != prompt.keys():
        return False
    for node_id, node in base.items():
        other = prompt[node_id]
        if node.get("class_type") != other.get("class_type") or node["inputs"].keys() != other["inputs"].keys():
            return False
        for name, value in node["inputs"].items():
            if (isinstance(value, list) or isinstance(other["inputs"][name], list)) and value != other["inputs"][name]:
                return False
    return True


def graph_for(graph: dict | None, base: dict, prompt: dict) -> dict | None:
    """A copy of the editor `graph` of API prompt `base`, showing the values of `prompt`, or None if it cannot."""
    if graph is None or not _same_structure(base, prompt):
        return None
    updated = copy.deepcopy(graph)
    writes: dict[tuple[int, Any], tuple[Any, Any]] = {}  # one widget may hold several API inputs (a promoted input)
    for node_id, node in base.items():
        for name, value in node["inputs"].items():
            new = prompt[node_id]["inputs"][name]
            if new == value and type(new) is type(value):
                continue
            slots = widget_slots(updated, node_id, node["inputs"], name)
            # The located widget must hold the library value: proof the mapping found the right one.
            if not slots or any(values[index] != value for values, index in slots):
                return None
            for values, index in slots:
                if writes.setdefault((id(values), index), (values, new))[1] != new:
                    return None
    for (_, index), (values, new) in writes.items():
        values[index] = new
    return updated
