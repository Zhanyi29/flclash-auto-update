"""Unit tests for ios/build_shortcuts.py."""

from __future__ import annotations

import plistlib
import re
import tempfile
import unittest
from pathlib import Path

from ios import build_shortcuts


def _iter_referenced_uuids(obj: object) -> list[str]:
    refs: list[str] = []
    if isinstance(obj, dict):
        if "OutputUUID" in obj and isinstance(obj["OutputUUID"], str):
            refs.append(obj["OutputUUID"])
        for value in obj.values():
            refs.extend(_iter_referenced_uuids(value))
    elif isinstance(obj, list):
        for item in obj:
            refs.extend(_iter_referenced_uuids(item))
    return refs


def _iter_strings(obj: object) -> list[str]:
    strings: list[str] = []
    if isinstance(obj, str):
        strings.append(obj)
    elif isinstance(obj, dict):
        for value in obj.values():
            strings.extend(_iter_strings(value))
    elif isinstance(obj, list):
        for item in obj:
            strings.extend(_iter_strings(item))
    return strings


class TestBuildShortcuts(unittest.TestCase):
    def test_build_all_writes_valid_binary_plists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = build_shortcuts.build_all(Path(tmp))
            self.assertEqual(
                [p.name for p in paths],
                [
                    build_shortcuts.IMPORT_SHORTCUT_FILENAME,
                    build_shortcuts.OPENER_SHORTCUT_FILENAME,
                ],
            )
            for path in paths:
                raw = path.read_bytes()
                self.assertTrue(raw.startswith(b"bplist00"), f"{path.name} is not binary plist")
                data = plistlib.loads(raw)
                self.assertIsInstance(data, dict)
                self.assertIn("WFWorkflowActions", data)
                self.assertEqual(data["WFWorkflowMinimumClientVersion"], 900)

    def test_import_shortcut_structure_and_references(self) -> None:
        data = build_shortcuts.build_import_shortcut_dict()
        self.assertEqual(data["WFWorkflowTypes"], ["ActionExtension"])
        self.assertEqual(
            data["WFWorkflowInputContentItemClasses"], ["WFSafariWebPageContentItem"]
        )
        self.assertEqual(data["WFWorkflowImportQuestions"], [])

        actions = data["WFWorkflowActions"]
        expected_ids = [
            "is.workflow.actions.runjavascriptonwebpage",
            "is.workflow.actions.getvalueforkey",
            "is.workflow.actions.conditional",
            "is.workflow.actions.alert",
            "is.workflow.actions.exit",
            "is.workflow.actions.conditional",
            "is.workflow.actions.getvalueforkey",
            "is.workflow.actions.openurl",
            "is.workflow.actions.waittoreturn",
            "is.workflow.actions.getvalueforkey",
            "is.workflow.actions.openurl",
        ]
        self.assertEqual(
            [a["WFWorkflowActionIdentifier"] for a in actions],
            expected_ids,
        )

        # Verify defined UUIDs cover every OutputUUID reference.
        defined_uuids = {
            a["WFWorkflowActionParameters"]["UUID"]
            for a in actions
            if "UUID" in a["WFWorkflowActionParameters"]
        }
        for ref in _iter_referenced_uuids(actions):
            self.assertIn(ref, defined_uuids)

        # Verify conditional grouping pairs start (0) and end (2) cleanly.
        self.assertEqual(
            actions[2]["WFWorkflowActionParameters"]["GroupingIdentifier"],
            actions[5]["WFWorkflowActionParameters"]["GroupingIdentifier"],
        )
        self.assertEqual(actions[2]["WFWorkflowActionParameters"]["WFControlFlowMode"], 0)
        self.assertEqual(actions[2]["WFWorkflowActionParameters"]["WFCondition"], 100)
        self.assertEqual(actions[5]["WFWorkflowActionParameters"]["WFControlFlowMode"], 2)

        # Verify JS targets moduleLinkValue, sublinkValue, and calls completion().
        js = actions[0]["WFWorkflowActionParameters"]["WFJavaScript"]
        for needle in (
            "moduleLinkValue",
            "sublinkValue",
            "shadowrocket://install?module=",
            "sub://",
            "completion(",
        ):
            self.assertIn(needle, js)

    def test_opener_shortcut_structure_and_import_question(self) -> None:
        data = build_shortcuts.build_opener_shortcut_dict()
        self.assertEqual(data["WFWorkflowTypes"], [])
        self.assertEqual(data["WFWorkflowInputContentItemClasses"], [])

        actions = data["WFWorkflowActions"]
        expected_ids = [
            "is.workflow.actions.url",
            "is.workflow.actions.openurl",
            "is.workflow.actions.delay",
            "is.workflow.actions.url",
            "is.workflow.actions.openurl",
        ]
        self.assertEqual(
            [a["WFWorkflowActionIdentifier"] for a in actions],
            expected_ids,
        )

        defined_uuids = {
            a["WFWorkflowActionParameters"]["UUID"]
            for a in actions
            if "UUID" in a["WFWorkflowActionParameters"]
        }
        for ref in _iter_referenced_uuids(actions):
            self.assertIn(ref, defined_uuids)

        questions = data["WFWorkflowImportQuestions"]
        self.assertEqual(len(questions), 1)
        q = questions[0]
        self.assertEqual(q["ActionIndex"], 3)
        self.assertEqual(q["Category"], "Parameter")
        self.assertEqual(q["ParameterKey"], "WFURLActionURL")
        self.assertIn(
            q["ParameterKey"],
            actions[q["ActionIndex"]]["WFWorkflowActionParameters"],
        )
        self.assertEqual(
            q["DefaultValue"],
            actions[q["ActionIndex"]]["WFWorkflowActionParameters"]["WFURLActionURL"],
        )
        self.assertEqual(
            actions[0]["WFWorkflowActionParameters"]["WFURLActionURL"],
            "shadowrocket://disconnect",
        )
        self.assertEqual(actions[2]["WFWorkflowActionParameters"]["WFDelayTime"], 1)

    def test_no_forbidden_personal_strings_in_generated_shortcuts(self) -> None:
        forbidden = (
            "zhanyi",
            "gwshudong",
            "gw树洞",
            "nihao.",
            "393575647756161024",
        )
        ipv4_re = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
        for payload in (
            build_shortcuts.build_import_shortcut_dict(),
            build_shortcuts.build_opener_shortcut_dict(),
        ):
            for text in _iter_strings(payload):
                lower = text.lower()
                for token in forbidden:
                    self.assertNotIn(token, lower)
                self.assertIsNone(ipv4_re.search(text), f"Unexpected IPv4 in: {text}")


if __name__ == "__main__":
    unittest.main()
