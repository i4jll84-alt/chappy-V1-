"""Run the current retrospective A/B/C proxy from the local V1 and strategy-lab archives."""

import argparse
import subprocess
import sys
from pathlib import Path

from build_inputs import dump

HERE = Path(__file__).resolve().parent
SOURCE_TREES = {
    "abc-stop-limits-20261201": "5c5e54f59b3b7f1354750d5c0ea9de9a8bf5f755",
    "final-shared-interest-20261202": "2a4406ddfc033635711b3aaa44d973afbe3f59d3",
}


def run(project, lab, output):
    if not output.is_relative_to(lab / "runs") or any(
        part.casefold().startswith("onedrive")
        for path in (project, lab, output)
        for part in path.parts
    ):
        raise ValueError("Choose a fresh directory under the local lab runs folder.")
    for name, commit in SOURCE_TREES.items():
        owner = lab / "runs/git-worktrees" / name
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=owner, text=True).strip()
        if (
            head != commit
            or subprocess.run(
                ["git", "diff", "--quiet", "HEAD", "--", "strategy_lab"], cwd=owner
            ).returncode
        ):
            raise ValueError(f"Research engine differs from the frozen source: {name}")
    output.mkdir(exist_ok=False)
    dump(output / "engine-versions.json", SOURCE_TREES)

    def invoke(script, *args):
        subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(HERE / script), *map(str, args)], check=True
        )

    for phase in ("prices", "balances"):
        invoke("build_inputs.py", phase, project, output)
    invoke("build_features.py", output)
    for trial in ("final", "verify"):
        for plan in ("ab", "c"):
            invoke("replay_plans.py", plan, project, lab, output, output / trial)
    invoke("validate.py", output, lab, output / "final", output / "verify", output / "verify")
    print(output / "final/all-periods.csv")


if __name__ == "__main__":
    arg = argparse.ArgumentParser(description=__doc__)
    arg.add_argument("--project", type=Path, default=HERE.parents[1])
    arg.add_argument("--lab", type=Path)
    arg.add_argument("--output", type=Path, required=True)
    args = arg.parse_args()
    project = args.project.resolve()
    lab = (args.lab or project.with_name(project.name + "トレード手法検討バックテスト用")).resolve()
    run(project, lab, args.output.resolve())
