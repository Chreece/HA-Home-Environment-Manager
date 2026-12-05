"""Find a canonical successful PR run for the main commit that merged it."""
from pathlib import Path
import os
import re
import sys
from urllib.parse import urlencode

# The workflow runs in isolated Python, so resolve this sibling explicitly.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from publish_release import GitHub, REPOSITORY, WORKFLOW

SHA = re.compile(r"[0-9a-f]{40}")


def find_run(api, sha):
    """Return a run and attempt only for an exact, same-repo merged PR."""
    if not SHA.fullmatch(sha):
        return None
    workflow = api.request("GET", "/actions/workflows/validate.yml")
    workflow_id = workflow.get("id")
    if (type(workflow_id) is not int or workflow.get("name") != WORKFLOW
            or workflow.get("path") != ".github/workflows/validate.yml"):
        return None
    for pr in api.request("GET", f"/commits/{sha}/pulls?per_page=30"):
        head = pr.get("head") or {}
        base = pr.get("base") or {}
        head_sha = head.get("sha") or ""
        if (pr.get("merge_commit_sha") != sha or not pr.get("merged_at")
                or base.get("ref") != "main"
                or (base.get("repo") or {}).get("full_name") != REPOSITORY
                or (head.get("repo") or {}).get("full_name") != REPOSITORY
                or not SHA.fullmatch(head_sha) or not head.get("ref")
                or type(pr.get("number")) is not int):
            continue
        endpoint = f"/actions/workflows/{workflow_id}/runs?"
        query = urlencode({"head_sha": head_sha, "event": "pull_request",
                           "status": "success", "per_page": 20})
        for run in api.request("GET", endpoint + query).get("workflow_runs", []):
            if (run.get("workflow_id") != workflow_id
                    or run.get("path") != ".github/workflows/validate.yml"
                    or run.get("event") != "pull_request"
                    or run.get("status") != "completed"
                    or run.get("conclusion") != "success"
                    or run.get("head_sha") != head_sha
                    or run.get("head_branch") != head["ref"]
                    or (run.get("repository") or {}).get("full_name") != REPOSITORY
                    or (run.get("head_repository") or {}).get("full_name") != REPOSITORY
                    or type(run.get("id")) is not int or run["id"] < 1
                    or type(run.get("run_attempt")) is not int or run["run_attempt"] < 1):
                continue
            # GitHub can clear the run's PR association after closing the PR.
            # The merge-commit lookup already binds the exact PR and its head;
            # only main-targeted PRs can upload the independently checked proof.
            linked_prs = run.get("pull_requests") or []
            if linked_prs and not any(
                p.get("number") == pr["number"] and p.get("base", {}).get("ref") == "main"
                for p in linked_prs
            ):
                continue
            return run["id"], run["run_attempt"]
    return None


if __name__ == "__main__":
    if result := find_run(GitHub(os.environ["GH_TOKEN"]), os.environ["GITHUB_SHA"]):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            print(f"run_id={result[0]}\nattempt={result[1]}", file=output)
    else:
        print("No matching successful PR validation. Running the full suite.")
