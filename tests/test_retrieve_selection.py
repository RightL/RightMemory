from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

import rightmemory.retrieve_selection as retrieve_selection_module
from rightmemory.retrieval_index import build_retrieval_corpus
from rightmemory.retrieve_selection import (
    LineRange,
    RetrieveDeliveryCoverage,
    RetrieveSelection,
    RetrieveSelectionError,
    RetrieveSelectionRenderer,
    SourceSelection,
    parse_retrieve_selection_json,
)


class RetrieveSelectionRendererTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.root = Path(self.tempdir.name)
        (self.root / "MEMORY.md").write_text(
            "# Memory\n\n"
            "## Project {#project}\n\n"
            "Project body.\n\n"
            "- `project-fact` A project fact. → []\n\n"
            "### Child {#child}\n\n"
            "Child body.\n\n"
            "- `child-fact` A child fact. → []\n\n"
            "## Detail {F#detail}\n\n"
            "Detail summary.\n\n"
            "## Notes {M#notes}\n\n"
            "Free-form evidence.\n\n"
            "## Review Skill {S#review-skill}\n\n"
            "Reusable instructions.\n\n"
            "## External API {MF#external-api}\n\n"
            "Mirrored relationship.\n\n"
            "## Provider Context {MQ#provider-context}\n\n"
            "Question relationship.\n",
            encoding="utf-8",
        )
        (self.root / "MEMORY_detail.md").write_text(
            "### Detail Topic {#detail-topic}\n\n"
            "Detail body.\n\n"
            "- `detail-fact` A detail fact. → []\n",
            encoding="utf-8",
        )
        (self.root / "MEMORY_notes.md").write_text(
            "# Notes\n\n"
            "Intro.\n\n"
            "## Example\n\n"
            "Before.\n\n"
            "```python\n"
            "print('one')\n"
            "print('two')\n"
            "```\n\n"
            "After.\n",
            encoding="utf-8",
        )
        (self.root / "MEMORY_SKILL_review-skill.md").write_text(
            "# Review Skill\n\nUse every instruction.\n",
            encoding="utf-8",
        )
        (self.root / "PURSUITS.md").write_text(
            "# Pursuits\n\n"
            "## Focus\n\n"
            "- `active-work`\n\n"
            "## Active\n\n"
            "### Active Work {#active-work}\n\n"
            "**State:** in progress\n\n"
            "**Next:**\n\n"
            "- Continue implementation\n",
            encoding="utf-8",
        )
        (self.root / "MEMORY_agent-corrections-writing.md").write_text(
            "# Agent Corrections\n\n"
            "### Prefer direct prose\n\n"
            "The earlier answer hid the conclusion behind excessive structure.\n\n"
            "### Define necessary terms\n\n"
            "The revised answer defined an unfamiliar term when it first appeared.\n",
            encoding="utf-8",
        )
        (self.root / "MEMORY_agent-corrections-design.md").write_text(
            "# Agent Corrections\n\n"
            "### Verify before changing behavior\n\n"
            "The earlier change assumed the cause instead of reproducing the failure.\n",
            encoding="utf-8",
        )
        canonical = self.root / ".runtime" / "shared_views" / "imports" / "external-api" / "dist"
        canonical.mkdir(parents=True)
        (canonical / "MEMORY.md").write_text(
            "# External\n\n"
            "## Tokens {#tokens} → []\n\n"
            "Token body.\n\n"
            "- `token-expiry` Tokens expire hourly. → []\n\n"
            "## Detail {F#mf-detail} → []\n\n"
            "## Incident Evidence {M#incident-evidence} → []\n\n"
            "## Review Checklist {S#review-checklist} → []\n",
            encoding="utf-8",
        )
        (canonical / "MEMORY_mf-detail.md").write_text(
            "# Deep Detail {#deep-detail} → []\n\nDeep body.\n",
            encoding="utf-8",
        )
        (canonical / "MEMORY_incident-evidence.md").write_text(
            "# Evidence\n\nLine one.\nLine two.\nLine three.\n",
            encoding="utf-8",
        )
        (canonical / "MEMORY_SKILL_review-checklist.md").write_text(
            "# Checklist\n\nReview every item.\n",
            encoding="utf-8",
        )
        (canonical / "manifest.toml").write_text(
            'version = 2\nview_id = "external-api"\ndocument_kind = "rightmemory-memory"\n',
            encoding="utf-8",
        )
        (canonical.parent / "view.md").write_text("# External API\n", encoding="utf-8")
        (canonical.parent / "recipe.toml").write_text(
            'version = 1\nview_id = "external-api"\nkind = "file"\nsecret = true\n',
            encoding="utf-8",
        )
        (canonical.parent / "rightmemory-shared-view.toml").write_text(
            'version = 2\nview_id = "external-api"\nkind = "file"\n',
            encoding="utf-8",
        )
        self.renderer = RetrieveSelectionRenderer(self.root, max_output_chars=100_000)

    def test_heading_and_node_selection_have_tree_semantics(self):
        heading = self.renderer.render(RetrieveSelection(ids=["project"]))
        node = self.renderer.render(RetrieveSelection(ids=["child-fact"]))

        self.assertIn("## Project {#project}", heading.text)
        self.assertIn("Project body.", heading.text)
        self.assertIn("### Child {#child}", heading.text)
        self.assertIn("- `child-fact`", heading.text)
        self.assertNotIn("## Detail {F#detail}", heading.text)
        self.assertIn("# Memory", node.text)
        self.assertIn("## Project {#project}", node.text)
        self.assertIn("### Child {#child}", node.text)
        self.assertIn("- `child-fact`", node.text)
        self.assertIn("Project body.", node.text)
        self.assertIn("Child body.", node.text)
        self.assertNotIn("- `project-fact`", node.text)
        self.assertNotIn("## Detail {F#detail}", node.text)

    def test_marked_examples_are_unselectable_even_via_a_parent_or_an_earlier_delivery(self):
        path = self.root / "MEMORY.md"
        before = "# Field guide {#guide}\n\nField sites.\n\n- `north` Site A. -> [rel:south]\n"
        sample = "- `south` Site B. -> []\n"
        after = "- `east` Site C. -> []\n"
        path.write_text(before + sample + after, encoding="utf-8")
        prior = self.renderer.render(RetrieveSelection(ids=["guide"])).delivery
        path.write_text(
            before + "<!-- rightmemory:example:start -->\n" + sample
            + "<!-- rightmemory:example:end -->\n" + after, encoding="utf-8",
        )
        (self.root / "PURSUITS.md").write_text(
            "<!-- rightmemory:pursuit-example:start -->\n## Trip {#trip}\nA tour.\n"
            "<!-- rightmemory:pursuit-example:end -->\n", encoding="utf-8",
        )
        expected = {"guide", "north", "east"}
        self.assertEqual(set(self.renderer.render(RetrieveSelection(ids=["guide"])).delivery.local_items), expected)
        self.assertEqual(set(self.renderer.current_delivery_selection(prior).ids), expected)
        indexed = build_retrieval_corpus(self.root).entries
        self.assertEqual({entry.key for entry in indexed if not entry.key.startswith("AC#")}, expected)
        for item_id in ("south", "trip"):
            with self.assertRaises(RetrieveSelectionError):
                self.renderer.render(RetrieveSelection(ids=[item_id]))
        path.write_text(before + after, encoding="utf-8")
        with self.assertRaises(RetrieveSelectionError):
            build_retrieval_corpus(self.root)

    def test_local_rendering_uses_the_canonical_index_without_shadow_parsers(self):
        rendered = self.renderer.render(RetrieveSelection(ids=["child-fact"]))

        self.assertEqual(
            rendered.text,
            "# Memory\n\n"
            "## Project {#project}\n\n"
            "Project body.\n\n"
            "### Child {#child}\n\n"
            "Child body.\n\n"
            "- `child-fact` A child fact. → []",
        )
        self.assertFalse(hasattr(retrieve_selection_module, "_TreeParser"))
        self.assertFalse(hasattr(retrieve_selection_module, "_LogicalGraph"))

    def test_f_detail_and_pursuit_focus_are_resolved(self):
        detail = self.renderer.render(RetrieveSelection(ids=["detail"]))
        pursuit = self.renderer.render(RetrieveSelection(ids=["active-work"]))

        self.assertIn("Detail summary.", detail.text)
        self.assertIn("### Detail Topic {#detail-topic}", detail.text)
        self.assertIn("- `detail-fact`", detail.text)
        self.assertIn("## Focus", pursuit.text)
        self.assertIn("- `active-work`", pursuit.text)
        self.assertIn("### Active Work {#active-work}", pursuit.text)
        self.assertIn("**State:** in progress", pursuit.text)

    def test_m_range_adds_heading_and_completes_fence_without_line_numbers(self):
        rendered = self.renderer.render(
            RetrieveSelection(
                sources=[
                    SourceSelection(
                        source_id="M#notes",
                        ranges=[LineRange(start=10, end=10)],
                    )
                ]
            )
        )

        self.assertIn("Source: `M#notes`", rendered.text)
        self.assertIn("## Example", rendered.text)
        self.assertIn("```python", rendered.text)
        self.assertIn("print('one')", rendered.text)
        self.assertIn("print('two')", rendered.text)
        self.assertNotRegex(rendered.text, r"(?m)^\d+: ")

    def test_skill_is_whole_and_ranges_are_rejected(self):
        rendered = self.renderer.render(
            RetrieveSelection(sources=[SourceSelection(source_id="S#review-skill")])
        )
        self.assertIn(
            "# Review Skill\n\nUse every instruction.",
            rendered.text.replace("\r\n", "\n"),
        )

        with self.assertRaisesRegex(RetrieveSelectionError, "complete skill"):
            self.renderer.render(
                RetrieveSelection(
                    sources=[
                        SourceSelection(
                            source_id="S#review-skill",
                            ranges=[LineRange(start=1, end=1)],
                        )
                    ]
                )
            )

    def test_mf_ids_are_scoped_and_metadata_is_not_exposed(self):
        rendered = self.renderer.render(
            RetrieveSelection(
                sources=[SourceSelection(source_id="MF#external-api", ids=["tokens"])]
            )
        )

        self.assertIn("## Tokens {#tokens}", rendered.text)
        self.assertIn("Token body.", rendered.text)
        self.assertIn("- `token-expiry`", rendered.text)
        self.assertNotIn("recipe.toml", rendered.text)
        self.assertNotIn("secret = true", rendered.text)

    def test_mf_delivery_is_namespaced_by_view(self):
        memory = self.root / "MEMORY.md"
        memory.write_text(
            memory.read_text(encoding="utf-8")
            + "\n## Billing API {MF#billing-api}\n\nMirrored billing relationship.\n",
            encoding="utf-8",
        )
        package = self.root / ".runtime" / "shared_views" / "imports" / "billing-api"
        dist = package / "dist"
        dist.mkdir(parents=True)
        (package / "view.md").write_text("# Billing API\n", encoding="utf-8")
        (package / "recipe.toml").write_text(
            'version = 1\nview_id = "billing-api"\nkind = "file"\n',
            encoding="utf-8",
        )
        (package / "rightmemory-shared-view.toml").write_text(
            'version = 2\nview_id = "billing-api"\nkind = "file"\n',
            encoding="utf-8",
        )
        (dist / "manifest.toml").write_text(
            'version = 2\nview_id = "billing-api"\ndocument_kind = "rightmemory-memory"\n',
            encoding="utf-8",
        )
        (dist / "MEMORY.md").write_text(
            "# Billing Tokens {#tokens} → []\n\nBilling token body.\n",
            encoding="utf-8",
        )
        first = self.renderer.render(
            RetrieveSelection(
                sources=[SourceSelection(source_id="MF#external-api", ids=["tokens"])]
            )
        )

        second = self.renderer.render(
            RetrieveSelection(
                sources=[SourceSelection(source_id="MF#billing-api", ids=["tokens"])]
            ),
        )

        self.assertIn("MF#external-api:tokens", first.delivery.source_items)
        self.assertIn("Billing token body.", second.text)

    def test_mf_f_detail_and_qualified_resources(self):
        detail = self.renderer.render(
            RetrieveSelection(
                sources=[SourceSelection(source_id="MF#external-api", ids=["deep-detail"])]
            )
        )
        evidence = self.renderer.render(
            RetrieveSelection(
                sources=[
                    SourceSelection(
                        source_id="MF#external-api/M#incident-evidence",
                        ranges=[LineRange(start=3, end=4)],
                    )
                ]
            )
        )
        skill = self.renderer.render(
            RetrieveSelection(
                sources=[SourceSelection(source_id="MF#external-api/S#review-checklist")]
            )
        )

        self.assertIn("# Deep Detail {#deep-detail}", detail.text)
        self.assertIn("Line one.", evidence.text)
        self.assertIn("Line two.", evidence.text)
        self.assertIn("Review every item.", skill.text)

    def test_direct_mf_ranges_and_invalid_qualification_are_rejected(self):
        with self.assertRaisesRegex(RetrieveSelectionError, "not line ranges"):
            self.renderer.render(
                RetrieveSelection(
                    sources=[
                        SourceSelection(
                            source_id="MF#external-api",
                            ranges=[LineRange(start=1, end=1)],
                        )
                    ]
                )
            )
        with self.assertRaisesRegex(ValueError, "qualified"):
            SourceSelection(source_id="MF#external-api/M#incident-evidence/deeper")
        with self.assertRaisesRegex(RetrieveSelectionError, "mismatched"):
            self.renderer.render(
                RetrieveSelection(
                    sources=[SourceSelection(source_id="MF#external-api/S#incident-evidence")]
                )
            )

    def test_selecting_outer_mf_heading_does_not_expand_import(self):
        rendered = self.renderer.render(RetrieveSelection(ids=["external-api"]))

        self.assertIn("Mirrored relationship.", rendered.text)
        self.assertNotIn("Token body.", rendered.text)

    def test_locally_modified_mf_package_fails_closed(self):
        path = (
            self.root
            / ".runtime"
            / "shared_views"
            / "imports"
            / "external-api"
            / "dist"
            / "MEMORY.md"
        )
        path.write_text("# Broken wrapper\n\nunaddressed text\n", encoding="utf-8")

        with self.assertRaisesRegex(RetrieveSelectionError, "invalid canonical mirrored view"):
            self.renderer.render(
                RetrieveSelection(
                    sources=[SourceSelection(source_id="MF#external-api", ids=["tokens"])]
                )
            )

    def test_mq_selection_is_local_and_deterministic(self):
        rendered = self.renderer.render(RetrieveSelection(ids=["provider-context"]))

        self.assertIn("Question relationship.", rendered.text)
        self.assertIn("Provider question context is available for `MQ#provider-context`.", rendered.text)
        with self.assertRaisesRegex(ValueError, "source_id must be an M#, S#, MF#"):
            SourceSelection(source_id="MQ#provider-context")

    def test_agent_correction_sources_use_numeric_entry_positions_without_ranges(self):
        source = SourceSelection(source_id="AC#writing", ids=["2"])

        self.assertEqual(source.ids, ["2"])
        for invalid_id in ("0", "01", "term"):
            with self.subTest(invalid_id=invalid_id):
                with self.assertRaisesRegex(ValueError, "one-based entry positions"):
                    SourceSelection(source_id="AC#writing", ids=[invalid_id])
        with self.assertRaisesRegex(ValueError, "does not accept line ranges"):
            SourceSelection(
                source_id="AC#design",
                ids=["1"],
                ranges=[LineRange(start=1, end=1)],
            )

    def test_agent_correction_selection_returns_the_complete_current_entry(self):
        rendered = self.renderer.render(
            RetrieveSelection(
                sources=[SourceSelection(source_id="AC#writing", ids=["2"])]
            )
        )

        self.assertEqual(
            rendered.delivery.source_items,
            {
                "AC#writing:2": hashlib.sha256(
                    (
                        "### Define necessary terms\n\n"
                        "The revised answer defined an unfamiliar term when it first appeared."
                    ).encode("utf-8")
                ).hexdigest()
            },
        )

        with self.assertRaisesRegex(RetrieveSelectionError, "unknown Agent Correction entry"):
            self.renderer.render(
                RetrieveSelection(
                    sources=[SourceSelection(source_id="AC#writing", ids=["3"])]
                )
            )
        with self.assertRaisesRegex(RetrieveSelectionError, "requires at least one entry id"):
            self.renderer.render(
                RetrieveSelection(sources=[SourceSelection(source_id="AC#writing")])
            )

    def test_agent_correction_entry_change_is_not_suppressed(self):
        selection = RetrieveSelection(
            sources=[SourceSelection(source_id="AC#design", ids=["1"])]
        )
        first = self.renderer.render(selection)

        unchanged = self.renderer.current_delivery_selection(
            first.delivery,
            unchanged_only=True,
        )
        self.assertEqual(unchanged.sources[0].ids, ["1"])

        path = self.root / "MEMORY_agent-corrections-design.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                "assumed the cause",
                "guessed the cause",
            ),
            encoding="utf-8",
        )

        changed = self.renderer.current_delivery_selection(
            first.delivery,
            unchanged_only=True,
        )
        revised = self.renderer.render(selection)

        self.assertEqual(changed.sources, [])
        self.assertNotEqual(first.delivery.source_items, revised.delivery.source_items)

    def test_delivery_never_suppresses_an_explicit_local_selection(self):
        first = self.renderer.render(RetrieveSelection(ids=["project-fact"]))
        unchanged = self.renderer.current_delivery_selection(
            first.delivery,
            unchanged_only=True,
        )
        second = self.renderer.render(RetrieveSelection(ids=["project-fact"]))

        self.assertEqual(unchanged.ids, ["project-fact"])
        self.assertIn("- `project-fact`", second.text)

    def test_delivery_never_suppresses_any_explicit_selection_kind(self):
        case = self.root / "learning/guidance/case.md"
        case.parent.mkdir(parents=True, exist_ok=True)
        case.write_text('Recent evidence.', encoding="utf-8")
        selection = RetrieveSelection(
            ids=["project-fact"],
            sources=[
                SourceSelection(
                    source_id="MF#external-api",
                    ids=["token-expiry"],
                ),
                SourceSelection(source_id="S#review-skill"),
                SourceSelection(source_id="L#guidance/case.md"),
                SourceSelection(
                    source_id="M#notes",
                    ranges=[LineRange(start=7, end=7)],
                ),
            ],
        )
        first = self.renderer.render(selection)
        unchanged = self.renderer.current_delivery_selection(
            first.delivery,
            unchanged_only=True,
        )

        repeated = self.renderer.render(
            selection,
        )

        self.assertEqual(unchanged.ids, ["project-fact"])
        self.assertEqual(
            {source.source_id for source in unchanged.sources},
            {"M#notes", "MF#external-api", "S#review-skill", "L#guidance/case.md"},
        )
        self.assertIn("- `project-fact`", repeated.text)
        self.assertIn("Tokens expire hourly.", repeated.text)
        self.assertIn("Use every instruction.", repeated.text)
        self.assertIn("Before.", repeated.text)
        self.assertIn("Recent evidence.", repeated.text)

    def test_current_delivery_selection_can_report_only_unchanged_coverage(self):
        case = self.root / "learning/guidance/case.md"
        case.parent.mkdir(parents=True, exist_ok=True)
        case.write_text('Recent evidence.', encoding="utf-8")
        first = self.renderer.render(
            RetrieveSelection(
                ids=["project-fact"],
                sources=[
                    SourceSelection(
                        source_id="MF#external-api",
                        ids=["token-expiry"],
                    ),
                    SourceSelection(source_id="S#review-skill"),
                SourceSelection(source_id="L#guidance/case.md"),
                    SourceSelection(
                        source_id="M#notes",
                        ranges=[LineRange(start=7, end=7)],
                    ),
                ],
                ),
        )

        unchanged = self.renderer.current_delivery_selection(
            first.delivery,
            unchanged_only=True,
        )

        self.assertEqual(unchanged.ids, ["project-fact"])
        self.assertEqual(
            {
                source.source_id: (
                    source.ids,
                    [(item.start, item.end) for item in source.ranges],
                )
                for source in unchanged.sources
            },
            {
                "M#notes": ([], [(7, 7)]),
                "MF#external-api": (["token-expiry"], []),
                "S#review-skill": ([], []),
                "L#guidance/case.md": ([], []),
            },
        )

        memory = self.root / "MEMORY.md"
        memory.write_text(
            memory.read_text(encoding="utf-8").replace(
                "A project fact.",
                "A revised project fact.",
            ),
            encoding="utf-8",
        )

        changed = self.renderer.current_delivery_selection(
            first.delivery,
            unchanged_only=True,
        )
        case = self.root / "learning/guidance/case.md"
        case.parent.mkdir(parents=True, exist_ok=True)
        case.write_text('Revised recent evidence.', encoding="utf-8")
        changed_recent = self.renderer.current_delivery_selection(
            first.delivery,
            unchanged_only=True,
        )

        self.assertNotIn("project-fact", changed.ids)
        self.assertNotIn("L#guidance/case.md", {source.source_id for source in changed_recent.sources})

    def test_changed_item_with_same_id_can_return(self):
        first = self.renderer.render(RetrieveSelection(ids=["project-fact"]))
        memory = self.root / "MEMORY.md"
        memory.write_text(
            memory.read_text(encoding="utf-8").replace("A project fact.", "A revised project fact."),
            encoding="utf-8",
        )

        unchanged = self.renderer.current_delivery_selection(
            first.delivery,
            unchanged_only=True,
        )
        revised = self.renderer.render(RetrieveSelection(ids=["project-fact"]))
        self.assertNotIn("project-fact", unchanged.ids)
        self.assertIn("A revised project fact.", revised.text)

    def test_changed_delivery_detection_is_consistent_across_selection_kinds(self):
        case = self.root / "learning/guidance/case.md"
        case.parent.mkdir(parents=True, exist_ok=True)
        case.write_text('Recent evidence.', encoding="utf-8")
        first = self.renderer.render(
            RetrieveSelection(
                ids=["detail-fact"],
                sources=[
                    SourceSelection(
                        source_id="MF#external-api",
                        ids=["token-expiry"],
                    ),
                    SourceSelection(source_id="S#review-skill"),
                SourceSelection(source_id="L#guidance/case.md"),
                    SourceSelection(
                        source_id="M#notes",
                        ranges=[LineRange(start=7, end=7)],
                    ),
                ],
                ),
        )
        replacements = [
            (self.root / "MEMORY_detail.md", "A detail fact.", "A revised detail fact."),
            (
                self.root
                / ".runtime"
                / "shared_views"
                / "imports"
                / "external-api"
                / "dist"
                / "MEMORY.md",
                "Tokens expire hourly.",
                "Tokens expire daily.",
            ),
            (
                self.root / "MEMORY_SKILL_review-skill.md",
                "Use every instruction.",
                "Use the revised instructions.",
            ),
            (self.root / "MEMORY_notes.md", "Before.", "Revised before."),
        ]
        for path, old, new in replacements:
            path.write_text(
                path.read_text(encoding="utf-8").replace(old, new),
                encoding="utf-8",
            )
        case = self.root / "learning/guidance/case.md"
        case.parent.mkdir(parents=True, exist_ok=True)
        case.write_text('Revised recent evidence.', encoding="utf-8")

        labels = self.renderer.changed_delivery_labels(
            first.delivery,
        )
        selectable = self.renderer.current_delivery_selection(
            first.delivery,
        )

        self.assertEqual(
            set(labels),
            {
                "local item `detail-fact`",
                "item `token-expiry` in `MF#external-api`",
                "source `M#notes`",
                "source `S#review-skill`",
                "source `L#guidance/case.md`",
            },
        )
        self.assertEqual(selectable.ids, ["detail-fact"])
        self.assertEqual(
            {source.source_id for source in selectable.sources},
            {"M#notes", "MF#external-api", "S#review-skill", "L#guidance/case.md"},
        )


    def test_strict_json_rejects_prose_and_unknown_fields(self):
        parsed = parse_retrieve_selection_json(
            '{"ids": ["project"], "sources": []}'
        )
        self.assertEqual(parsed.ids, ["project"])
        with self.assertRaises(RetrieveSelectionError):
            parse_retrieve_selection_json(
                'Here: {"ids": [], "sources": []}'
            )
        with self.assertRaises(RetrieveSelectionError):
            parse_retrieve_selection_json(
                '{"ids": [], "sources": [], "reason": "x"}'
            )
        with self.assertRaises(RetrieveSelectionError):
            parse_retrieve_selection_json('{"ids": []}')

    def test_output_limit_rejects_instead_of_truncating(self):
        renderer = RetrieveSelectionRenderer(self.root, max_output_chars=20)
        with self.assertRaisesRegex(RetrieveSelectionError, "select less content"):
            renderer.render(RetrieveSelection(ids=["project"]))


class RetrieveDeliveryCoverageTests(unittest.TestCase):
    def test_merge_updates_versions_without_dropping_other_kinds(self):
        old = RetrieveDeliveryCoverage(
            local_items={"one": "old"},
            complete_sources={"L#guidance/case.md": "case-hash"},
        )
        newer = RetrieveDeliveryCoverage(local_items={"one": "new", "two": "v"})

        merged = old.merged(newer)

        self.assertEqual(merged.local_items, {"one": "new", "two": "v"})
        self.assertEqual(merged.complete_sources, {"L#guidance/case.md": "case-hash"})


if __name__ == "__main__":
    unittest.main()
