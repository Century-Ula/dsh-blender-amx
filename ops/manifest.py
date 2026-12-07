"""Contract family/op names (generated — do not edit by hand).

Names only: this file records the upstream 33-family / 217-op directory so our
own registry can report honest coverage. No upstream code or help text lives here.
Regenerate with: node tools/gen-ops-manifest.mjs
"""

CONTRACT_FAMILIES = {
    "sculpt": [
        "scan",
        "setup",
        "apply",
        "filter",
        "mask",
        "remesh",
        "selftest",
        "help"
    ],
    "fix": [
        "repair",
        "decimate",
        "selftest",
        "help"
    ],
    "uv": [
        "stats",
        "smart_project",
        "unwrap",
        "project",
        "pack",
        "selftest",
        "help"
    ],
    "print": [
        "walls",
        "overhang",
        "report",
        "selftest",
        "help"
    ],
    "sweep": [
        "analyze",
        "build",
        "selftest",
        "help"
    ],
    "audit": [
        "mesh",
        "scene",
        "duplicates",
        "connectivity",
        "gate",
        "drift",
        "measure",
        "snap_floaters",
        "overlap",
        "interference",
        "purge_orphans",
        "selftest",
        "gate_selftest",
        "help"
    ],
    "qc": [
        "compare",
        "compare_basic",
        "compare_auto",
        "align_iou",
        "align_rotate",
        "mask_auto",
        "mask_sweep",
        "metrics",
        "profile",
        "profile_diff",
        "robustness_check",
        "self_check",
        "load",
        "crop",
        "mask",
        "help"
    ],
    "qc_render": [
        "views",
        "catalog",
        "help"
    ],
    "pipe": [
        "run",
        "put",
        "get",
        "list",
        "clear",
        "selftest",
        "help"
    ],
    "shape": [
        "draft",
        "draft_check",
        "plan",
        "sections",
        "loft",
        "fit",
        "search",
        "regions",
        "panels",
        "revolve",
        "selftest",
        "help"
    ],
    "vehicle": [
        "spec",
        "package",
        "sections",
        "loft",
        "panels",
        "regions",
        "fit",
        "base",
        "selftest",
        "help"
    ],
    "clearance": [
        "check",
        "selftest",
        "help"
    ],
    "human": [
        "base",
        "measure",
        "spec",
        "head",
        "selftest",
        "help"
    ],
    "ext": [
        "gltf_validate",
        "ext_mesh_check"
    ],
    "face": [
        "ratios",
        "compare",
        "selftest",
        "help"
    ],
    "img": [
        "scan",
        "rectify",
        "crop",
        "annotate",
        "diff",
        "digest",
        "probe",
        "measure",
        "calib",
        "selftest",
        "help"
    ],
    "assembly": [
        "scan",
        "manifest",
        "merge",
        "repair",
        "export",
        "gate",
        "selftest",
        "help"
    ],
    "blockout": [
        "base",
        "batch",
        "export",
        "turntable",
        "refsheet",
        "selftest",
        "help"
    ],
    "eval": [
        "run",
        "selftest",
        "help"
    ],
    "calib": [
        "run",
        "selftest",
        "help"
    ],
    "visualreport": [
        "report",
        "selftest",
        "help"
    ],
    "shapesolve": [
        "solve",
        "selftest",
        "help"
    ],
    "gate": [
        "plan",
        "run",
        "preflight",
        "checkpoint",
        "deliver",
        "selftest",
        "help"
    ],
    "material": [
        "scan",
        "build",
        "apply",
        "bake",
        "selftest",
        "help"
    ],
    "render_guard": [
        "render_state",
        "render_wait",
        "render_reset",
        "render_guard_install",
        "render_guard_selftest"
    ],
    "render": [
        "lock",
        "status",
        "help"
    ],
    "deliver": [
        "export",
        "verify",
        "help"
    ],
    "motion": [
        "joints",
        "joint",
        "infer_axis",
        "measure",
        "export_urdf",
        "export_usda",
        "status",
        "reset",
        "selftest",
        "help"
    ],
    "generator": [
        "save",
        "run",
        "list",
        "get",
        "diff",
        "selftest",
        "help"
    ],
    "plan": [
        "load",
        "validate",
        "order",
        "build",
        "graph",
        "status",
        "diag",
        "help"
    ],
    "contract": [
        "status",
        "help",
        "reset",
        "register_component",
        "register_connection",
        "register_envelope",
        "check_envelope",
        "check_interference",
        "check_interface",
        "destructive_guard",
        "evidence",
        "ledger",
        "report",
        "verify",
        "flip",
        "advance",
        "mate_check",
        "fit_help",
        "interference_report"
    ],
    "gui": [
        "frame",
        "shading",
        "open",
        "help"
    ],
    "montage": [
        "montage",
        "help"
    ]
}

CONTRACT_COUNTS = {"families":33,"ops":217}
