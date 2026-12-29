import io
import json
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from rightmemory.curation_cli import main as curate_main
from rightmemory.curation_history import MAX_RECENT_EVIDENCE_CHARS, CandidateHistory, history_rows
from rightmemory.embedding_retrieval import EmbeddingServiceError
from rightmemory.git_storage import git_blobs
from rightmemory.learning import (
    LEARNING_DOMAINS, LearningCandidate, _candidate_data, _candidate_id, _sha256,
    list_learning_candidates, record_learning_processed, withdraw_learning_candidate,
)
from rightmemory.learning_coordinator import LearningClaimLost
from rightmemory.learning_service import LearningService
from rightmemory.retrieval_index import build_retrieval_corpus
from tests.isolated_write_test_base import IsolatedWriteTestBase
from tests.test_embedding_retrieval import FakeClient


class CurationHistoryTests(IsolatedWriteTestBase):
    def setUp(self):
        super().setUp()
        (self.root / ".git/info").mkdir(exist_ok=True)
        with (self.root / ".git/info/exclude").open("a", encoding="utf-8") as stream:
            stream.write("\n/rightmemory.toml\n")
        self.config = self.root / "rightmemory.toml"
        self.config.write_text("[curation.batch]\ntrigger_candidates=1\n", encoding="utf-8")
        self.service = LearningService(self.root)

    def _seed(self, observations):
        # Model an imported collection with many observations in one commit.
        now = datetime.now(UTC)
        directory = self.root / "learning/candidates"
        directory.mkdir(parents=True, exist_ok=True)
        items = []
        for i, (age, evidence) in enumerate(observations):
            session = f"archive-{i}"
            key = _candidate_id(session, None, _sha256(evidence))
            timestamp = (now - age).isoformat().replace("+00:00", "Z")
            candidate = LearningCandidate(key, session, None, timestamp, evidence)
            path = directory / f"{key}.json"
            path.write_text(json.dumps(_candidate_data(candidate), ensure_ascii=False), encoding="utf-8")
            items.append(candidate)
        self._git("add", "learning")
        self._git("commit", "-m", "Capture records")
        return items

    def _retire(self, items):
        for domain in LEARNING_DOMAINS:
            record_learning_processed(self.root, domain, [item.candidate_id for item in items])
        self._git("add", "-A", "learning")
        self._git("commit", "-m", "Complete review")

    def _start(self):
        self.service.submit("open", "Station inventory reconciliation")
        return self.service.begin()["task_id"]

    def _finish(self, task):
        for domain in LEARNING_DOMAINS:
            child = self.service.begin_child(task, domain)
            self.service.complete_child(task, domain, child["attempt"])
        self.service.complete(task)

    def test_history_age_and_count_precede_search_and_do_not_change_pending_or_retrieval(self):
        items = self._seed([(timedelta(hours=i), f"Porcelain sample {i}") for i in range(1, 152)])
        self._retire(items)
        task = self._start()
        claim = self.service.coordinator.current_claim("all")
        view = CandidateHistory.load(self.root, claim)
        self.assertEqual(view.recent, items[:50])
        self.assertEqual(view.older, items[50:150])
        self.assertEqual(len(claim.candidate_ids), 1)
        self.assertEqual(len(list_learning_candidates(self.root)), 1)
        corpus = build_retrieval_corpus(self.root)
        self.assertEqual(sum(e.pending for e in corpus.entries), 1)
        self.assertFalse(any("Porcelain" in e.text for e in corpus.entries))
        found = self.service.search_past_candidates(task, "porcelain")
        self.assertEqual([row["candidate_id"] for row in found["matches"]], [c.candidate_id for c in items[50:60]])
        with self.assertRaises(ValueError):
            self.service.search_past_candidates(task, items[-1].candidate_id)
        self.assertEqual(self.service.coordinator.current_claim("all"), claim)

    def test_old_withdrawn_and_future_records_stay_out_of_the_model(self):
        recent, older, expired, withdrawn, future = self._seed([
            (timedelta(days=1), "Map archive"), (timedelta(days=89), "校样\nVolume Ω"),
            (timedelta(days=91), "Discarded schedule"), (timedelta(days=2), "Withdrawn memo"),
            (timedelta(days=-10), "Future entry"),
        ])
        withdraw_learning_candidate(self.root, withdrawn.candidate_id)
        self._retire([recent, older, expired, future])
        with self.config.open("a", encoding="utf-8") as stream:
            stream.write('[curation.history]\nrecent_candidates=1\n[retrieve]\nbackend="embedding"\n'
                         '[retrieve.embedding]\nurl="http://localhost"\n')
        task = self._start()
        with patch("rightmemory.embedding_retrieval.EmbeddingServiceClient", return_value=FakeClient()) as factory:
            client = factory.return_value
            with patch.object(client, "embed", wraps=client.embed) as embed:
                result = self.service.search_past_candidates(task, "Volume")
                self.assertEqual(result["backend"], "embedding")
                self.assertEqual(result["matches"][0]["candidate_id"], older.candidate_id)
                self.assertEqual([call.args[0] for call in embed.call_args_list if not call.kwargs["query"]],
                                 [[older.evidence]])
                self.service.search_past_candidates(task, "archive")
                self.assertEqual(client.document_counts, [1])
            self.assertFalse((self.root / ".runtime/embedding_retrieval/vectors.json").exists())
            with patch.object(client, "info", side_effect=EmbeddingServiceError("offline")):
                fallback = self.service.search_past_candidates(task, "校样")
                self.assertEqual(fallback["backend"], "literal_fallback")
                self.assertEqual(fallback["matches"][0]["candidate_id"], older.candidate_id)
        for candidate in (withdrawn, expired, future):
            with self.assertRaises(ValueError):
                self.service.search_past_candidates(task, candidate.candidate_id)

    def test_processed_withdrawal_invalidates_history_across_services(self):
        item, other = self._seed([(timedelta(hours=i), f"Rail register {i}") for i in (1, 2)])
        self._retire([item, other])
        with patch("rightmemory.learning.git_blobs", wraps=git_blobs) as blobs:
            task = self._start()
            service = LearningService(self.root)
            service.begin_child(task, "memory")
            self.assertTrue(service.search_past_candidates(task, item.candidate_id)["matches"])
            self.assertEqual(blobs.call_count, 1)
        self.assertEqual(self.service.withdraw(item.candidate_id)["status"], "withdrawn")
        with self.assertRaises(ValueError):
            service.search_past_candidates(task, item.candidate_id)
        self.assertTrue(service.search_past_candidates(task, other.candidate_id)["matches"])
        self._finish(task)
        self.assertEqual(self.service.submit(item.session_id, item.evidence)["status"], "withdrawn")

    def test_disabled_history_skips_git_and_blocks_lookup(self):
        item, = self._seed([(timedelta(hours=1), "Imported catalog")])
        self._retire([item])
        with self.config.open("a", encoding="utf-8") as stream:
            stream.write("[curation.history]\nmax_candidates=0\n")
        with patch("rightmemory.learning.git_blobs", side_effect=AssertionError("history read")):
            task = self._start()
            self.assertEqual(self.service.search_past_candidates(task, "catalog")["matches"], [])
            with self.assertRaises(ValueError):
                self.service.search_past_candidates(task, item.candidate_id)
            self._finish(task)

    def test_missing_historical_object_does_not_block_new_work(self):
        self._retire(self._seed([(timedelta(hours=1), "Previous inventory")]))
        with (
            patch("rightmemory.learning.git_blobs", side_effect=RuntimeError("missing object")),
            self.assertLogs("rightmemory.learning_service", level="WARNING"),
        ):
            task = self._start()
            self._finish(task)
        self.assertFalse(list_learning_candidates(self.root))
        self.assertIsNone(self.service.coordinator.current_claim("all"))

    def test_worker_preparation_failure_can_be_retried(self):
        task = self._start()
        with patch("rightmemory.prompt.build_cli_agent_instructions", side_effect=OSError("unavailable")):
            with self.assertRaises(OSError):
                self.service.begin_child(task, "memory")
        child = self.service.begin_child(task, "memory")
        self.assertTrue(Path(child["instructions_file"]).is_file())
        self._finish(task)

    def test_recent_history_can_resume_with_smaller_search_pages(self):
        items = self._seed([(timedelta(hours=1), "a" * 20_000), (timedelta(hours=2), "b" * 125_000)])
        view = CandidateHistory(items, [])
        short, long = history_rows(view.recent, max_chars=MAX_RECENT_EVIDENCE_CHARS)
        self.assertNotIn("next_offset", short)
        self.assertEqual(long["next_offset"], 100_000)
        key = long["candidate_id"]
        page, = view.search(self.root, key, offset=long["next_offset"])["matches"]
        self.assertEqual(page["next_offset"], 124_000)
        last, = view.search(self.root, key, offset=page["next_offset"])["matches"]
        self.assertNotIn("next_offset", last)
        self.assertEqual(len(last["evidence"]), 1_000)

    def test_real_completion_paging_cli_and_task_lifetime(self):
        evidence = "Ω" * 25_000
        key = self.service.submit("first", evidence)["candidate_id"]
        task = self.service.begin()["task_id"]
        self._finish(task)
        next_task = self._start()
        view = CandidateHistory.load(self.root, self.service.coordinator.current_claim("all"))
        first, = history_rows(view.recent)
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = curate_main(["--root", str(self.root), "search-history", "--task", next_task,
                                "--need", key, "--offset", str(first["next_offset"])])
        self.assertEqual(code, 0)
        page, = json.loads(stdout.getvalue())["matches"]
        self.assertEqual(first["evidence"] + page["evidence"], evidence)
        self.assertNotIn("next_offset", page)
        with self.assertRaises(LearningClaimLost):
            self.service.search_past_candidates(task, key)
        self._finish(next_task)
        self.assertFalse(list_learning_candidates(self.root))
        self.assertEqual(self.service.begin()["status"], "not_ready")
        maintenance = self.service.begin(mode="maintain")
        with self.assertRaises(ValueError):
            self.service.search_past_candidates(maintenance["task_id"], key)
