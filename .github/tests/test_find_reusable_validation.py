"""Only a canonical, successful, same-repository merged PR can supply proof."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from find_reusable_validation import find_run, REPOSITORY, WORKFLOW

SHA = "1" * 40
PR_SHA = "2" * 40
WORKFLOW_PATH = ".github/workflows/validate.yml"


class Api:
    workflow = {"id": 9, "name": WORKFLOW, "path": WORKFLOW_PATH}

    def __init__(self):
        repository = {"full_name": REPOSITORY}
        self.pr = {
            "merge_commit_sha": SHA, "merged_at": "2026-12-05T00:00:00Z", "number": 175,
            "base": {"ref": "main", "repo": repository},
            "head": {"sha": PR_SHA, "ref": "fix/relay", "repo": repository},
        }
        self.run = {
            "workflow_id": 9, "path": WORKFLOW_PATH, "event": "pull_request",
            "status": "completed", "conclusion": "success", "head_sha": PR_SHA, "head_branch": "fix/relay",
            "repository": repository, "head_repository": repository,
            "id": 1001, "run_attempt": 2, "pull_requests": [
                {"number": 175, "base": {"ref": "main"}},
            ],
        }

    def request(self, method, path):
        assert method == "GET"
        if path == "/actions/workflows/validate.yml":
            return self.workflow
        if path == f"/commits/{SHA}/pulls?per_page=30":
            return [self.pr]
        if path.startswith("/actions/workflows/9/runs?"):
            assert f"head_sha={PR_SHA}" in path
            return {"workflow_runs": [self.run]}
        raise AssertionError(path)


class FindReusableValidation(unittest.TestCase):
    def test_selects_exact_run_and_attempt(self):
        self.assertEqual(find_run(Api(), SHA), (1001, 2))

    def test_rejects_unmerged_wrong_commit_wrong_base_and_forks(self):
        for key, value in {
            "merge_commit_sha": PR_SHA, "merged_at": None,
            "head": {"sha": PR_SHA, "repo": {"full_name": "fork/HEM"}},
            "base": {"ref": "dev", "repo": {"full_name": REPOSITORY}},
        }.items():
            with self.subTest(key=key):
                api = Api()
                api.pr[key] = value
                self.assertIsNone(find_run(api, SHA))

    def test_rejects_other_workflow_commits_jobs_and_attempts(self):
        for key, value in {
            "workflow_id": 8, "path": ".github/workflows/other.yml", "event": "push",
            "status": "in_progress", "conclusion": "failure", "head_sha": SHA,
            "head_repository": {"full_name": "fork/HEM"}, "run_attempt": 0,
            "head_branch": "other-branch",
            "pull_requests": [{"number": 174, "base": {"ref": "main"}}],
        }.items():
            with self.subTest(key=key):
                api = Api()
                api.run = deepcopy(api.run)
                api.run[key] = value
                self.assertIsNone(find_run(api, SHA))

    def test_verified_pr_survives_github_removing_closed_pr_association(self):
        api = Api()
        api.run["pull_requests"] = []
        self.assertEqual(find_run(api, SHA), (1001, 2))

    def test_rejects_invalid_main_sha(self):
        self.assertIsNone(find_run(Api(), "unrecognized"))


if __name__ == "__main__":
    unittest.main()
