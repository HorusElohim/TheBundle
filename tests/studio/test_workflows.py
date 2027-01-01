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

"""The workflow library on the shipped LTX-2.3 and Wan 2.2 templates: parsed only, nothing runs."""

import json

import pytest

from bundle.studio.graph import graph_for, widget_slots
from bundle.studio.hub import SEED_WORKFLOWS
from bundle.studio.workflows import (
    EXPORT_HINT,
    WorkflowError,
    WorkflowLibrary,
    apply_values,
    detect_controls,
    parse_api,
    resolve_seeds,
)

TEMPLATES = {
    "video_ltx2_3_t2v": {
        "267:266/value": ("text", "Prompt"),
        "267:237/noise_seed": ("seed", "RandomNoise · noise_seed"),
        "267:257/value": ("int", "Width"),
        "267:258/value": ("int", "Height"),
        "267:225/value": ("int", "Duration"),
        "75/filename_prefix": ("string", "Save Video · filename_prefix"),
        "267:247/text": ("text", "CLIP Text Encode (Prompt) · negative"),  # its title does not say so; its link does
    },
    "video_wan2_2_14B_t2v": {
        "128:89/text": ("text", "CLIP Text Encode (Positive Prompt)"),
        "128:81/noise_seed": ("seed", "KSampler (Advanced) · noise_seed"),
        "128:74/width": ("int", "Empty Hunyuan Video 1.0 Latent · width"),
        "128:74/height": ("int", "Empty Hunyuan Video 1.0 Latent · height"),
        "128:126/value": ("float", "Float (Duration)"),
        "80/filename_prefix": ("string", "Save Video · filename_prefix"),
        "128:72/text": ("text", "CLIP Text Encode (Negative Prompt)"),
    },
    "image_qwen_image_2_1_seedvr2_2x": {
        "459:474/on_false": ("text", "Prompt"),  # also written to the enhancer 459:471, the switch's other arm
        "459:458/seed": ("seed", "KSampler · seed"),
        "66:54/seed": ("seed", "KSampler · seed"),
        "13/aspect_ratio": ("string", "Resolution Selector · aspect_ratio"),
        "13/megapixels": ("float", "Resolution Selector · megapixels"),
        "9/filename_prefix": ("string", "Save Image · filename_prefix"),
        "461/filename_prefix": ("string", "Save Image (Advanced) · filename_prefix"),
    },
}


def template(name: str) -> tuple[dict, dict]:
    read = lambda suffix: json.loads((SEED_WORKFLOWS / f"{name}{suffix}").read_text(encoding="utf-8"))  # noqa: E731
    return read(".api.json"), read(".json")


@pytest.mark.parametrize("name", TEMPLATES)
def test_controls_of_the_shipped_templates(name):
    api, _ = template(name)
    controls = {control.key: control for control in detect_controls(api)}
    for key, (kind, label) in TEMPLATES[name].items():
        assert (controls[key].kind, controls[key].label) == (kind, label)
    node, _, field = next(iter(TEMPLATES[name])).rpartition("/")
    assert controls[f"{node}/{field}"].default == api[node]["inputs"][field]
    assert next(iter(controls)) == next(iter(TEMPLATES[name]))  # the prompt leads the form, negative prompts trail
    # Wan's second sampler adds no noise, so its seed is not a control.
    assert "128:78/noise_seed" not in controls


@pytest.mark.parametrize("name", TEMPLATES)
def test_random_seed_and_values_reach_prompt_and_editor_graph(name):
    api, graph = template(name)
    prompt_key, seed_key = list(TEMPLATES[name])[:2]
    requested = apply_values(api, {prompt_key: "a lighthouse in a storm", seed_key: -1})
    prompt, seeds = resolve_seeds(requested)
    node, _, field = seed_key.rpartition("/")
    assert requested[node]["inputs"][field] == -1
    assert 0 <= prompt[node]["inputs"][field] == seeds[seed_key] < 2**53
    assert api[node]["inputs"][field] != -1  # the library prompt is untouched
    shown = graph_for(graph, api, prompt)
    assert shown is not None
    # No copy of the library prompt survives, not even the by-name copy the frontend prefers on load.
    library_prompt = json.dumps(api[prompt_key.rpartition("/")[0]]["inputs"][prompt_key.rpartition("/")[2]])
    assert library_prompt in json.dumps(graph)
    assert library_prompt not in json.dumps(shown)
    for key in (prompt_key, seed_key):
        node, _, field = key.rpartition("/")
        slots = widget_slots(shown, node, api[node]["inputs"], field)
        assert slots and all(values[index] == prompt[node]["inputs"][field] for values, index in slots)


@pytest.mark.parametrize("name", sorted(path.name.removesuffix(".api.json") for path in SEED_WORKFLOWS.glob("*.api.json")))
def test_every_literal_of_a_template_is_found_where_its_editor_graph_holds_it(name):
    """The widget mapping never lands on a wrong value: each located widget holds the API export's value."""
    api, graph = template(name)
    located = 0
    for node_id, node in api.items():
        for field, value in node["inputs"].items():
            if isinstance(value, list):
                continue
            slots = widget_slots(graph, node_id, node["inputs"], field)
            if slots is not None:
                located += 1
                assert all(values[index] == value for values, index in slots), (node_id, field)
    assert located >= 40


def test_qwen_offers_one_prompt_for_both_switch_arms_and_hides_its_internal_literals():
    api, _ = template("image_qwen_image_2_1_seedvr2_2x")
    controls = {control.key: control for control in detect_controls(api)}
    assert controls.keys() == TEMPLATES["image_qwen_image_2_1_seedvr2_2x"].keys()  # no system prompt, no mask size
    assert controls["459:474/on_false"].mirrors == ["459:471/prompt"]
    prompt = apply_values(api, {"459:474/on_false": "a lighthouse in a storm", "13/megapixels": 2})
    assert prompt["459:474"]["inputs"]["on_false"] == prompt["459:471"]["inputs"]["prompt"] == "a lighthouse in a storm"
    assert prompt["13"]["inputs"]["megapixels"] == 2.0
    assert {node: prompt[node] for node in ("459:475", "500")} == {node: api[node] for node in ("459:475", "500")}


def test_shared_nodes_keep_their_controls():
    """A system prompt or text generator that also feeds an ordinary input stays an ordinary control."""
    api, _ = template("image_qwen_image_2_1_seedvr2_2x")
    shared = json.loads(json.dumps(api))
    shared["1"] = {"class_type": "CLIPTextEncode", "inputs": {"text": ["459:475", 0], "clip": ["459:453", 0]}}
    shared["2"] = {"class_type": "PreviewAny", "inputs": {"source": ["459:471", 0]}}
    controls = {control.key: control for control in detect_controls(shared)}
    assert "459:475/value" in controls and "459:474/on_false" not in controls


def test_a_promoted_widget_shows_the_one_value_of_every_input_it_feeds():
    """Qwen's subgraph instance holds the prompt and seed; its inner nodes keep stale copies, and its one prompt widget
    feeds both arms of the enhancer switch. Different values for one widget cannot be shown, so the graph is dropped."""
    api, graph = template("image_qwen_image_2_1_seedvr2_2x")
    prompt = json.loads(json.dumps(api))
    for node, field, value in (
        ("459:474", "on_false", "a lighthouse"),
        ("459:471", "prompt", "a lighthouse"),
        ("459:458", "seed", 7),
    ):
        prompt[node]["inputs"][field] = value
    shown = graph_for(graph, api, prompt)
    assert shown is not None
    instance = next(node for node in shown["nodes"] if node["id"] == 459)
    assert instance["widgets_values"][0] == instance["widgets_values_named"]["prompt"] == "a lighthouse"
    assert instance["widgets_values"][11] == instance["widgets_values_named"]["seed"] == 7
    prompt["459:471"]["inputs"]["prompt"] = "a storm"
    assert graph_for(graph, api, prompt) is None


def test_a_structural_change_drops_the_editor_graph():
    api, graph = template("video_ltx2_3_t2v")
    changed = json.loads(json.dumps(api))
    changed["267:240"]["inputs"]["text"] = ["267:266", 0]
    assert graph_for(graph, api, changed) is None
    assert graph_for(graph, api, api) == graph


def test_invalid_values_and_unknown_inputs_are_refused():
    api, _ = template("video_ltx2_3_t2v")
    with pytest.raises(WorkflowError, match="Width"):
        apply_values(api, {"267:257/value": "wide"})
    with pytest.raises(WorkflowError, match="seed"):
        apply_values(api, {"267:237/noise_seed": -2})
    with pytest.raises(WorkflowError, match="Unknown inputs"):
        apply_values(api, {"267:240/clip": 1})


def test_editor_documents_are_refused_with_the_export_hint():
    _, graph = template("video_ltx2_3_t2v")
    with pytest.raises(WorkflowError) as refused:
        parse_api(graph)
    assert str(refused.value) == EXPORT_HINT and "Workflow → Export (API)" in EXPORT_HINT


def test_library_is_seeded_once_and_keeps_the_owners_changes(tmp_path):
    library = WorkflowLibrary(tmp_path, SEED_WORKFLOWS)
    assert library.names() == ["image_qwen_image_2_1_seedvr2_2x", "video_ltx2_3_t2v", "video_wan2_2_14B_t2v"]
    assert library.get("video_ltx2_3_t2v").graph is not None
    api, _ = template("video_wan2_2_14B_t2v")
    library.save("video_wan2_2_14B_t2v", api)  # saved without its graph
    WorkflowLibrary(tmp_path, SEED_WORKFLOWS)
    assert library.get("video_wan2_2_14B_t2v").graph is None
    with pytest.raises(WorkflowError):
        library.save("../escape", api)
