#!/usr/bin/env python3
"""Build unsigned binary-plist iOS .shortcut files for Shadowrocket 3.1/3.2 import.

The generated files are intended to be signed on macOS using:
    shortcuts sign --mode anyone --input <unsigned.shortcut> --output <signed.shortcut>
"""

from __future__ import annotations

import argparse
import plistlib
from pathlib import Path

# Deterministic UUIDs so rebuilds are reproducible.
UUID_JS = "11111111-1111-4111-8111-000000000001"
UUID_ERR = "11111111-1111-4111-8111-000000000002"
UUID_IF_ERR = "11111111-1111-4111-8111-000000000003"
UUID_31 = "11111111-1111-4111-8111-000000000004"
UUID_32 = "11111111-1111-4111-8111-000000000005"

UUID_OPEN_DISC = "22222222-2222-4222-8222-000000000001"
UUID_TUTORIAL = "22222222-2222-4222-8222-000000000002"

DEFAULT_TUTORIAL_URL = (
    "https://your-provider.example.com/user/tutorial?os=iOS&client=Shadowrocket"
)

IMPORT_SHORTCUT_FILENAME = "Shadowrocket-Import-3.1-and-3.2.shortcut"
OPENER_SHORTCUT_FILENAME = "Open-Shadowrocket-Tutorial.shortcut"

EXTRACT_JS = """\
var modEl = document.getElementById('moduleLinkValue');
var subEl = document.getElementById('sublinkValue');
var modUrl = modEl ? modEl.value.trim() : '';
var subUrl = subEl ? subEl.value.trim() : '';
if (!modUrl || !subUrl) {
  var src = typeof importSublink === 'function' ? importSublink.toString() : '';
  var m = src.match(/https?:\\/\\/[^'"\\s]+/);
  if (m) {
    if (!modUrl) modUrl = m[0] + '&via=shadowrocket_module';
    if (!subUrl) subUrl = m[0] + '&via=shadowrocket';
  }
}
if (!modUrl || !subUrl) {
  completion({ error: '未找到 3.1/3.2 链接，请先在 Safari 登录并打开 Shadowrocket 教程页' });
} else {
  completion({
    step31: 'shadowrocket://install?module=' + encodeURIComponent(modUrl),
    step32: 'sub://' + btoa(subUrl)
  });
}"""


def _action_output_attachment(output_uuid: str, output_name: str) -> dict:
    return {
        "Value": {
            "OutputName": output_name,
            "OutputUUID": output_uuid,
            "Type": "ActionOutput",
        },
        "WFSerializationType": "WFTextTokenAttachment",
    }


def _extension_input_attachment() -> dict:
    return {
        "Value": {"Type": "ExtensionInput"},
        "WFSerializationType": "WFTextTokenAttachment",
    }


def _text_token_single_output(output_uuid: str, output_name: str) -> dict:
    return {
        "Value": {
            "attachmentsByRange": {
                "{0, 1}": {
                    "OutputName": output_name,
                    "OutputUUID": output_uuid,
                    "Type": "ActionOutput",
                }
            },
            "string": "\ufffc",
        },
        "WFSerializationType": "WFTextTokenString",
    }


def build_import_shortcut_dict() -> dict:
    """Return the plist dictionary for Shadowrocket-Import-3.1-and-3.2.shortcut."""
    js_output = _action_output_attachment(UUID_JS, "JavaScript Result")
    err_output = _action_output_attachment(UUID_ERR, "Dictionary Value")

    actions = [
        # 0: Run JavaScript on active Safari page
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.runjavascriptonwebpage",
            "WFWorkflowActionParameters": {
                "UUID": UUID_JS,
                "WFInput": _extension_input_attachment(),
                "WFJavaScript": EXTRACT_JS,
            },
        },
        # 1: Extract "error" key from JS result dictionary
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.getvalueforkey",
            "WFWorkflowActionParameters": {
                "UUID": UUID_ERR,
                "WFDictionaryKey": "error",
                "WFInput": js_output,
            },
        },
        # 2: If error Has Any Value (100)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": UUID_IF_ERR,
                "WFCondition": 100,
                "WFControlFlowMode": 0,
                "WFInput": {
                    "Type": "Variable",
                    "Variable": err_output,
                },
            },
        },
        # 3: Show alert with error message
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.alert",
            "WFWorkflowActionParameters": {
                "WFAlertActionCancelButtonShown": False,
                "WFAlertActionMessage": _text_token_single_output(
                    UUID_ERR, "Dictionary Value"
                ),
                "WFAlertActionTitle": "无法提取订阅链接",
            },
        },
        # 4: Exit shortcut
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.exit",
            "WFWorkflowActionParameters": {},
        },
        # 5: End If
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": UUID_IF_ERR,
                "WFControlFlowMode": 2,
            },
        },
        # 6: Extract "step31" (module install URL)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.getvalueforkey",
            "WFWorkflowActionParameters": {
                "UUID": UUID_31,
                "WFDictionaryKey": "step31",
                "WFInput": _action_output_attachment(UUID_JS, "JavaScript Result"),
            },
        },
        # 7: Open 3.1 module URL in Shadowrocket
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.openurl",
            "WFWorkflowActionParameters": {
                "WFInput": _action_output_attachment(UUID_31, "Dictionary Value"),
            },
        },
        # 8: Wait to return to Shortcuts after saving 3.1
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.waittoreturn",
            "WFWorkflowActionParameters": {},
        },
        # 9: Extract "step32" (sub:// subscription URL)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.getvalueforkey",
            "WFWorkflowActionParameters": {
                "UUID": UUID_32,
                "WFDictionaryKey": "step32",
                "WFInput": _action_output_attachment(UUID_JS, "JavaScript Result"),
            },
        },
        # 10: Open 3.2 subscription URL in Shadowrocket
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.openurl",
            "WFWorkflowActionParameters": {
                "WFInput": _action_output_attachment(UUID_32, "Dictionary Value"),
            },
        },
    ]

    return {
        "WFWorkflowActions": actions,
        "WFWorkflowClientVersion": "2605.0.5",
        "WFWorkflowHasOutputFallback": False,
        "WFWorkflowIcon": {
            "WFWorkflowIconGlyphNumber": 59771,
            "WFWorkflowIconStartColor": 4282601983,
        },
        "WFWorkflowImportQuestions": [],
        "WFWorkflowInputContentItemClasses": ["WFSafariWebPageContentItem"],
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowNoInputBehavior": {
            "Name": "WFWorkflowNoInputBehaviorShowError",
            "Parameters": {
                "Error": "请先在 Safari 打开 Shadowrocket 教程页，再点底部分享按钮运行此快捷指令。"
            },
        },
        "WFWorkflowTypes": ["ActionExtension"],
    }


def build_opener_shortcut_dict() -> dict:
    """Return the plist dictionary for Open-Shadowrocket-Tutorial.shortcut."""
    actions = [
        # 0: Disconnect URL
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.url",
            "WFWorkflowActionParameters": {
                "UUID": UUID_OPEN_DISC,
                "WFURLActionURL": "shadowrocket://disconnect",
            },
        },
        # 1: Open shadowrocket://disconnect
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.openurl",
            "WFWorkflowActionParameters": {
                "WFInput": _action_output_attachment(UUID_OPEN_DISC, "URL"),
            },
        },
        # 2: Wait 1 second
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.delay",
            "WFWorkflowActionParameters": {
                "WFDelayTime": 1,
            },
        },
        # 3: Tutorial URL (prompted once on import via WFWorkflowImportQuestions)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.url",
            "WFWorkflowActionParameters": {
                "UUID": UUID_TUTORIAL,
                "WFURLActionURL": DEFAULT_TUTORIAL_URL,
            },
        },
        # 4: Open tutorial page in Safari
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.openurl",
            "WFWorkflowActionParameters": {
                "WFInput": _action_output_attachment(UUID_TUTORIAL, "URL"),
            },
        },
    ]

    return {
        "WFWorkflowActions": actions,
        "WFWorkflowClientVersion": "2605.0.5",
        "WFWorkflowHasOutputFallback": False,
        "WFWorkflowIcon": {
            "WFWorkflowIconGlyphNumber": 59746,
            "WFWorkflowIconStartColor": 2071128575,
        },
        "WFWorkflowImportQuestions": [
            {
                "ActionIndex": 3,
                "Category": "Parameter",
                "DefaultValue": DEFAULT_TUTORIAL_URL,
                "ParameterKey": "WFURLActionURL",
                "Text": "请输入你的 Shadowrocket 教程页网址（只需填写一次）：",
            }
        ],
        "WFWorkflowInputContentItemClasses": [],
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowTypes": [],
    }


def build_all(out_dir: Path) -> list[Path]:
    """Write both unsigned binary-plist .shortcut files into out_dir."""
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs = [
        (out_dir / IMPORT_SHORTCUT_FILENAME, build_import_shortcut_dict()),
        (out_dir / OPENER_SHORTCUT_FILENAME, build_opener_shortcut_dict()),
    ]
    written: list[Path] = []
    for path, payload in outputs:
        data = plistlib.dumps(payload, fmt=plistlib.FMT_BINARY)
        path.write_bytes(data)
        written.append(path)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build unsigned iOS .shortcut files for Shadowrocket 3.1/3.2 import."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("ios/dist"),
        help="Output directory for generated .shortcut files (default: ios/dist)",
    )
    args = parser.parse_args(argv)
    for path in build_all(args.out_dir):
        print(f"Generated: {path} ({path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
