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

"""The workflow library: ComfyUI API prompts in one directory, each with its optional editor graph.

`<name>.api.json` is what runs (ComfyUI's server executes the API format only); `<name>.json`, when present, is the
editor graph it was exported from, kept for provenance and for opening a job in ComfyUI.
"""

from __future__ import annotations

import copy
import json
import re
import secrets
import shutil
from pathlib import Path
from typing import Any, Literal

from bundle.core import logger
from bundle.core.data import Data, Field

log = logger.get_logger(__name__)

API_SUFFIX, GRAPH_SUFFIX = ".api.json", ".json"
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
EXPORT_HINT = (
    "This is a ComfyUI editor workflow, and ComfyUI's server runs only the API format. In ComfyUI, open the workflow "
    "and choose Workflow → Export (API), then upload that file; the editor file can be added alongside as its graph."
)
SEED_INPUTS = frozenset({"seed", "noise_seed"})
SIZE_INPUTS = frozenset({"width", "height"})
FRAME_INPUTS = frozenset({"length", "frames", "num_frames", "frame_count", "frames_number", "video_length"})
PRIMITIVE_NODES = frozenset({"PrimitiveInt", "PrimitiveFloat"})
PRIMITIVE_TITLE = re.compile(r"width|height|duration|frame|fps|length", re.IGNORECASE)
RANDOM_SEED = -1
RANDOM_SEED_BOUND = 2**53  # exact in JSON numbers and in the ComfyUI frontend

ControlKind = Literal["text", "string", "int", "float", "seed"]
KIND_ORDER: dict[str, int] = {"text": 0, "seed": 1, "int": 2, "float": 2, "string": 3}
# Inputs whose meaning comes from their node's class: offered with this kind, or never offered (None).
CLASS_INPUTS: dict[tuple[str, str], ControlKind | None] = {
    ("ResolutionSelector", "aspect_ratio"): "string",
    ("ResolutionSelector", "megapixels"): "float",
    ("SolidMask", "width"): None,  # a mask's size, not the output's
    ("SolidMask", "height"): None,
}


class WorkflowError(ValueError):
    """A workflow document Studio cannot run; the message says why and what to do."""


class Control(Data):
    """One input of the API prompt that Studio offers as a form field, with the workflow's value as default."""

    key: str  # "<node id>/<input name>"
    node: str
    input: str
    label: str
    kind: ControlKind
    default: Any
    mirrors: list[str] = Field(default_factory=list)  # more "<node id>/<input name>" keys that take the same value


class Workflow(Data):
    name: str
    api: dict[str, Any]
    graph: dict[str, Any] | None = None
    controls: list[Control] = Field(default_factory=list)


class WorkflowSummary(Data):
    name: str
    nodes: int
    controls: int
    has_graph: bool


def parse_api(document: Any) -> dict[str, Any]:
    """The API prompt in `document`, or a `WorkflowError` saying why it is not one."""
    if isinstance(document, dict) and isinstance(document.get("nodes"), list):
        raise WorkflowError(EXPORT_HINT)
    if not isinstance(document, dict) or not document:
        raise WorkflowError("A ComfyUI API workflow is a JSON object of nodes keyed by id.")
    for node_id, node in document.items():
        if not (isinstance(node, dict) and isinstance(node.get("class_type"), str) and isinstance(node.get("inputs"), dict)):
            raise WorkflowError(f"Node {node_id!r} has no class_type and inputs: this is not a ComfyUI API workflow.")
    return document


def parse_graph(document: Any) -> dict[str, Any] | None:
    if document is None:
        return None
    if not (isinstance(document, dict) and isinstance(document.get("nodes"), list)):
        raise WorkflowError("The editor graph must be a ComfyUI workflow file (an object with a nodes list).")
    return document


def _control(node_id: str, node: dict, name: str, value: Any, negative: bool) -> Control | None:
    """The form field for one literal input, if it is a prompt, seed, size, frame count or filename prefix."""
    kind: ControlKind | None = None
    class_type, title = node["class_type"], node.get("_meta", {}).get("title") or node["class_type"]
    is_int = isinstance(value, int) and not isinstance(value, bool)
    if (class_type, name) in CLASS_INPUTS:
        kind = CLASS_INPUTS[class_type, name]
    elif name in SEED_INPUTS and is_int and node["inputs"].get("add_noise") != "disable":
        kind = "seed"
    elif isinstance(value, str) and name in {"text", "value"} and ("TextEncode" in class_type or "String" in class_type):
        kind = "text"
    elif name == "filename_prefix" and isinstance(value, str):
        kind = "string"
    elif (name in SIZE_INPUTS | FRAME_INPUTS and is_int) or (
        class_type in PRIMITIVE_NODES and name == "value" and PRIMITIVE_TITLE.search(title)
    ):
        kind = "float" if class_type == "PrimitiveFloat" or isinstance(value, float) else "int" if is_int else None
    if kind is None:
        return None
    label = title if name in {"text", "value"} else f"{title} · {name}"
    if kind == "text" and negative and "negative" not in label.lower():
        label = f"{label} · negative"
    return Control(key=f"{node_id}/{name}", node=node_id, input=name, label=label, kind=kind, default=value)


Consumers = dict[str, list[tuple[str, str]]]  # node id → the (node id, input name) pairs its outputs feed


def _consumers(api: dict[str, Any]) -> Consumers:
    """For each node, the (node id, input name) pairs its outputs are linked to."""
    consumers: Consumers = {}
    for node_id, node in api.items():
        for name, value in node["inputs"].items():
            if isinstance(value, list) and value and isinstance(value[0], str):
                consumers.setdefault(value[0], []).append((node_id, name))
    return consumers


def _prompt_switch(api: dict[str, Any], consumers: Consumers, node_id: str, node: dict) -> Control | None:
    """The user prompt of an enhancer switch: the prompt as typed, or a text generator's rewrite of it.

    ComfyUI's prompt-enhancer subgraphs feed one prompt to both arms; the API export holds it twice, so Studio offers it
    once and writes both. A generator that feeds anything but its switch is not taken over.
    """
    literal, arm = node["inputs"].get("on_false"), node["inputs"].get("on_true")
    if node["class_type"] != "ComfySwitchNode" or not isinstance(literal, str) or not isinstance(arm, list) or not arm:
        return None
    generator = api.get(arm[0])
    if (
        generator is None
        or not generator["class_type"].startswith("TextGenerate")
        or not isinstance(generator["inputs"].get("prompt"), str)
        or consumers.get(arm[0]) != [(node_id, "on_true")]
    ):
        return None
    return Control(
        key=f"{node_id}/on_false",
        node=node_id,
        input="on_false",
        label="Prompt",
        kind="text",
        default=literal,
        mirrors=[f"{arm[0]}/prompt"],
    )


def detect_controls(api: dict[str, Any]) -> list[Control]:
    """The controllable inputs of an API prompt: prompts (negative last), seeds, sizes and frames, the output prefix.

    A prompt is negative when its node feeds a `negative` input, whatever its title says; a text that only ever feeds
    `system_prompt` inputs is the workflow's own instruction, not a prompt.
    """
    consumers = _consumers(api)
    negatives = {node_id for node_id, uses in consumers.items() if any(name == "negative" for _, name in uses)}
    internal = {node_id for node_id, uses in consumers.items() if all(name == "system_prompt" for _, name in uses)}
    controls = [
        control
        for node_id, node in api.items()
        if node_id not in internal
        for name, value in node["inputs"].items()
        if not isinstance(value, list) and (control := _control(node_id, node, name, value, node_id in negatives))
    ]
    controls += [control for node_id, node in api.items() if (control := _prompt_switch(api, consumers, node_id, node))]
    return sorted(controls, key=lambda control: (KIND_ORDER[control.kind], "negative" in control.label.lower()))


def _coerce(control: Control, value: Any) -> Any:
    try:
        if control.kind in {"text", "string"}:
            if not isinstance(value, str):
                raise TypeError
            return value
        if control.kind == "float":
            return float(value)
        number = int(value)
        if isinstance(value, bool) or number != float(value) or (control.kind == "seed" and number < RANDOM_SEED):
            raise ValueError
        return number
    except (TypeError, ValueError):
        raise WorkflowError(f"{control.label}: {value!r} is not a valid {control.kind} value.") from None


def apply_values(api: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    """A copy of `api` with the given control values set; an unknown key is an error, not ignored."""
    controls = {control.key: control for control in detect_controls(api)}
    if unknown := sorted(set(values) - set(controls)):
        raise WorkflowError(f"Unknown inputs for this workflow: {', '.join(unknown)}")
    prompt = copy.deepcopy(api)
    for key, value in values.items():
        control, value = controls[key], _coerce(controls[key], value)
        for target in (key, *control.mirrors):
            node, _, name = target.rpartition("/")
            prompt[node]["inputs"][name] = value
    return prompt


def resolve_seeds(prompt: dict[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
    """Replace every seed of -1 with a random one; return the prompt and every seed it now carries."""
    resolved = copy.deepcopy(prompt)
    seeds: dict[str, int] = {}
    for control in detect_controls(resolved):
        if control.kind != "seed":
            continue
        inputs = resolved[control.node]["inputs"]
        if inputs[control.input] == RANDOM_SEED:
            inputs[control.input] = secrets.randbelow(RANDOM_SEED_BOUND)
        seeds[control.key] = inputs[control.input]
    return resolved, seeds


def check_name(name: str) -> str:
    stem = name.removesuffix(API_SUFFIX).removesuffix(GRAPH_SUFFIX)
    if not NAME.match(stem):
        raise WorkflowError("A workflow name uses letters, digits, '.', '_' or '-' (at most 80) and starts with one.")
    return stem


class WorkflowLibrary:
    """One directory of workflows; seeded once with the files of `seeds` it does not hold yet."""

    def __init__(self, root: Path, seeds: Path | None = None) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        if seeds is not None and seeds.is_dir():
            self._seed(seeds)

    def _seed(self, seeds: Path) -> None:
        for source in sorted(seeds.glob(f"*{API_SUFFIX}")):
            name = source.name.removesuffix(API_SUFFIX)
            if (self.root / source.name).exists():
                continue
            for origin in (source, seeds / f"{name}{GRAPH_SUFFIX}"):
                if origin.is_file():
                    shutil.copyfile(origin, self.root / origin.name)
            log.info("workflow library seeded with %s", name)

    def _path(self, name: str, suffix: str) -> Path:
        return self.root / f"{check_name(name)}{suffix}"

    def names(self) -> list[str]:
        return sorted(path.name.removesuffix(API_SUFFIX) for path in self.root.glob(f"*{API_SUFFIX}"))

    def summaries(self) -> list[WorkflowSummary]:
        summaries = []
        for name in self.names():
            workflow = self.get(name)
            summary = WorkflowSummary(
                name=name, nodes=len(workflow.api), controls=len(workflow.controls), has_graph=workflow.graph is not None
            )
            summaries.append(summary)
        return summaries

    def get(self, name: str) -> Workflow:
        path = self._path(name, API_SUFFIX)
        if not path.is_file():
            raise KeyError(name)
        api = parse_api(json.loads(path.read_text(encoding="utf-8")))
        graph_path = self._path(name, GRAPH_SUFFIX)
        graph = parse_graph(json.loads(graph_path.read_text(encoding="utf-8"))) if graph_path.is_file() else None
        return Workflow(name=check_name(name), api=api, graph=graph, controls=detect_controls(api))

    def save(self, name: str, api: Any, graph: Any = None) -> Workflow:
        """Store a workflow; without a graph, an older graph of the same name is removed, since it no longer matches."""
        api, graph = parse_api(api), parse_graph(graph)
        self._path(name, API_SUFFIX).write_text(json.dumps(api, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        graph_path = self._path(name, GRAPH_SUFFIX)
        if graph is None:
            graph_path.unlink(missing_ok=True)
        else:
            graph_path.write_text(json.dumps(graph, ensure_ascii=False) + "\n", encoding="utf-8")
        return self.get(name)
