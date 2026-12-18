"""GLB validators that can run without Blender."""

import json

from validators.contract import SkeletonDefinition
from validators.gltf import GLB, IDENTITY, animations, columns, distance, product
from validators.report import Report


def verify_weights(model, skin_index, joint_count, tolerance, report):
    vertex_count = 0
    for node in model.nodes:
        if node.get("skin") != skin_index:
            continue
        mesh = model.at(model.doc["meshes"], node["mesh"])
        for index, primitive in enumerate(mesh["primitives"]):
            subject = f"{node.get('name', 'mesh')} primitive {index}"
            attributes = primitive["attributes"]
            positions = model.accessor(attributes["POSITION"], "VEC3", {5126})
            joint_sets = {name[7:] for name in attributes if name.startswith("JOINTS_")}
            weight_sets = {name[8:] for name in attributes if name.startswith("WEIGHTS_")}
            if not joint_sets or joint_sets != weight_sets or "0" not in joint_sets:
                report.error("skin_attributes", subject, "Skinned geometry needs paired JOINTS and WEIGHTS attributes")
                continue
            pairs = []
            for suffix in sorted(joint_sets):
                joint_accessor = attributes[f"JOINTS_{suffix}"]
                weight_accessor = attributes[f"WEIGHTS_{suffix}"]
                weight_format = model.at(model.doc["accessors"], weight_accessor)
                if weight_format["componentType"] != 5126 and weight_format.get("normalized") is not True:
                    raise ValueError(f"{subject}: integer skin weights must be normalized")
                joints = model.accessor(joint_accessor, "VEC4", {5121, 5123})
                weights = model.accessor(weight_accessor, "VEC4", {5121, 5123, 5126})
                if len(joints) != len(positions) or len(weights) != len(positions):
                    raise ValueError(f"{subject}: skin attribute count differs from POSITION")
                pairs.append((joints, weights))
            invalid = 0
            for vertex in range(len(positions)):
                influences = [(joint, weight) for joints, weights in pairs
                              for joint, weight in zip(joints[vertex], weights[vertex])]
                if (any(type(joint) is not int or not 0 <= joint < joint_count or not 0 <= weight <= 1
                        for joint, weight in influences)
                        or abs(sum(weight for _, weight in influences) - 1) > tolerance):
                    invalid += 1
            vertex_count += len(positions)
            if invalid:
                report.error("skin_weights", subject, f"{invalid} vertices have invalid joint indices or weights")
    return vertex_count


def skeleton(inputs, settings, report):
    model = GLB(inputs["main"])
    expected = SkeletonDefinition.model_validate_json(inputs["skeleton"].read_bytes()).joints
    skins = model.doc.get("skins", [])
    if not skins:
        report.error("missing_skin", "main", "The model has no skin")
        return
    report.metrics["skins"] = len(skins)
    report.metrics["weighted_vertices"] = 0
    for index, skin in enumerate(skins):
        joint_indices = skin["joints"]
        actual = model.skeleton(joint_indices)
        missing = sorted(expected.keys() - actual.keys())
        extras = sorted(actual.keys() - expected.keys())
        subject = f"skin {index}"
        if missing:
            report.error("missing_joints", subject, f"Missing required joints: {', '.join(missing)}")
        if extras and not settings["allow_extra_joints"]:
            report.error("extra_joints", subject, f"Unexpected joints: {', '.join(extras)}")
        comparable = {actual[name] for name in expected.keys() & actual.keys()}
        for name, joint in sorted(expected.items()):
            if name not in actual:
                continue
            node_index = actual[name]
            parent = model.nearest_parent(node_index, comparable)
            actual_parent = model.node(parent).get("name") if parent is not None else None
            if actual_parent != joint.parent:
                report.error("joint_parent", name, f"Expected parent {joint.parent!r}, found {actual_parent!r}")
            if joint.matrix is not None and distance(model.locals[node_index], columns(joint.matrix)) > settings["rest_tolerance"]:
                report.error("rest_transform", name, "Local rest transform differs from the skeleton definition")
        binds = (
            [columns(row) for row in model.accessor(skin["inverseBindMatrices"], "MAT4", {5126})]
            if "inverseBindMatrices" in skin else [IDENTITY] * len(joint_indices)
        )
        if len(binds) < len(joint_indices):
            raise ValueError(f"{subject}: too few inverse bind matrices")
        bind_spaces = [product(model.worlds[joint], bind) for joint, bind in zip(joint_indices, binds)]
        if not bind_spaces or any(
            distance(space, bind_spaces[0]) > settings["bind_tolerance"] or
            abs(space[0][0] * (space[1][1] * space[2][2] - space[1][2] * space[2][1])
                - space[0][1] * (space[1][0] * space[2][2] - space[1][2] * space[2][0])
                + space[0][2] * (space[1][0] * space[2][1] - space[1][1] * space[2][0])) < 1e-10
            for space in bind_spaces
        ):
            report.error("bind_pose", subject, "Inverse bind matrices disagree with the joint rest transforms")
        vertices = verify_weights(model, index, len(joint_indices), settings["weight_tolerance"], report)
        report.metrics["weighted_vertices"] += vertices
        if not vertices:
            report.error("unbound_skin", subject, "No weighted mesh vertices use this skin")


def animation(inputs, settings, report):
    rig, source = GLB(inputs["main"]), GLB(inputs["clips"])
    joints = rig.skeleton(sorted(rig.skin_joints()))
    if not joints:
        report.error("missing_skin", "main", "The target model has no skin joints")
        return
    source_joints = source.skeleton(sorted(source.skin_joints())) if source.skin_joints() else None
    source_matches = (
        {name: index for name, index in source_joints.items() if name in joints} if source_joints is not None else
        source.skeleton(i for i, node in enumerate(source.nodes) if node.get("name") in joints)
    )
    targets = set(source_matches.values())
    target_rig = set(joints.values())
    for name, index in sorted(source_matches.items()):
        src_parent = source.nearest_parent(index, targets)
        rig_parent = rig.nearest_parent(joints[name], target_rig)
        src_name = None if src_parent is None else source.node(src_parent).get("name")
        rig_name = None if rig_parent is None else rig.node(rig_parent).get("name")
        if rig_name != src_name:
            report.error("animation_joint_parent", name, "Clip and target skeletons have different parent joints")
        elif distance(source.worlds[index], rig.worlds[joints[name]]) > settings["rest_tolerance"]:
            report.error("animation_rest_pose", name, "Clip and target joint rest transforms differ")
    durations = {}
    for name, tracks in animations(source):
        duration = max(times[-1] for times, _, _ in tracks.values())
        durations[name] = duration
        if (duration < settings["min_duration"] or
                settings["max_duration"] is not None and duration > settings["max_duration"]):
            report.error("clip_duration", name, f"Duration {duration:.4g} seconds is outside the configured range")
        animated = {index for index, _ in tracks}
        unknown = [source.node(index).get("name", f"node {index}") for index in sorted(animated - targets)]
        if unknown:
            report.error("animation_targets", name, f"Channels target unmapped joints: {', '.join(unknown)}")
    report.metrics["clip_duration_seconds"] = durations
    for name in sorted(set(settings["required_clips"]) - durations.keys()):
        report.error("missing_clip", name, "Required animation clip is absent")
    if not durations:
        report.error("missing_animation", "clips", "The clip file has no animations")


OPERATIONS = {"validate.skeleton": skeleton, "validate.animation": animation}


def run(processor, inputs, settings, outputs):
    report = Report(processor)
    try:
        OPERATIONS[processor](inputs, settings, report)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
        report.error("invalid_input", "inputs", str(error))
    report.write(outputs["main"])
