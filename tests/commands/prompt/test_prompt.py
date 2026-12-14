import os
from pathlib import Path
from string import Template

from giterator.testing import Repo
from testfixtures import ShouldRaise, TempDir, compare

from chimera.agents.claude import Claude
from chimera.commands.prompt import HOLES, PACKAGED, Prompt, names, resolve, review_step
from chimera.config import UserError
from tests.cli import Command, OtherHarness, action_logs

_STEP = (
    "Run `/code-review high 43101` to gather the PR's diff and produce findings. "
    'If `code-review` is not available in this session, do not quietly substitute another '
    'review: make the first line of your report "`code-review` is not available here — '
    'reviewed by hand", then review `gh pr diff 43101` yourself for correctness, tests '
    "and the project's own rules."
)


def project_dir(tmpdir: TempDir, repo: Repo) -> Path:
    tmpdir.dump('project/config.yaml', {'kind': 'project', 'repo': str(repo.path)})
    os.chdir(tmpdir / 'project')  # the CLI infers the project (and its prompts dir) from cwd
    return tmpdir / 'project'


class TestNames:
    def test_derived_from_the_packaged_templates(self) -> None:
        compare(names(), expected=['pr', 'review'])

    def test_every_name_has_its_holes_declared(self) -> None:
        compare(sorted(HOLES), expected=names())

    def test_every_hole_a_packaged_template_uses_is_declared(self) -> None:
        # the reverse doesn't hold: a hole the renderer offers ($SOURCE) may go unused by
        # the packaged text and still be there for a project's own template to reach for
        for name in names():
            text = (PACKAGED / f'{name}.md').read_text()
            compare(
                sorted(set(Template(text).get_identifiers()) - {h.name for h in HOLES[name]}),
                expected=[],
                prefix=f'{name} uses undeclared holes',
            )


class TestResolve:
    def test_packaged_without_an_override(self, tmpdir: TempDir) -> None:
        compare(
            resolve(tmpdir / 'prompts', 'review'),
            expected=Prompt('review', PACKAGED / 'review.md', overridden=False),
        )

    def test_the_projects_copy_when_there_is_one(self, tmpdir: TempDir) -> None:
        override = tmpdir.makedir('prompts') / 'review.md'
        override.write_text('Ours.\n')
        prompt = resolve(tmpdir / 'prompts', 'review')
        compare(prompt, expected=Prompt('review', override, overridden=True))
        compare(prompt.text, expected='Ours.\n')

    def test_a_directory_of_that_name_is_not_an_override(self, tmpdir: TempDir) -> None:
        tmpdir.makedir('prompts/review.md')
        compare(
            resolve(tmpdir / 'prompts', 'review'),
            expected=Prompt('review', PACKAGED / 'review.md', overridden=False),
        )

    def test_an_unknown_name_refuses_with_the_known_ones(self, tmpdir: TempDir) -> None:
        with ShouldRaise(UserError('no prompt template named plan — there is pr, review')):
            resolve(tmpdir / 'prompts', 'plan')


class TestReviewStep:
    def test_runs_the_harness_review_skill_on_the_pr(self) -> None:
        compare(review_step(Claude(), 43101), expected=_STEP)

    def test_another_harness_names_its_own_skill(self) -> None:
        step = review_step(OtherHarness(), 7)
        assert step.startswith("Run `/audit high 7` to gather the PR's diff")
        assert 'If `audit` is not available in this session' in step

    def test_unfilled_it_points_at_the_pr_hole(self) -> None:
        compare(review_step(Claude()), expected=_STEP.replace('43101', '$PR'))


class TestHole:
    def test_a_default_renders_as_the_harness_would_fill_it(self) -> None:
        (review,) = (hole for hole in HOLES['review'] if hole.name == 'REVIEW')
        compare(review.value(Claude()), expected=review_step(Claude()))
        compare(review.flag, expected='--review')

    def test_a_launch_filled_hole_renders_as_a_placeholder(self) -> None:
        (pr,) = (hole for hole in HOLES['review'] if hole.name == 'PR')
        compare(pr.value(Claude()), expected='<the pull request number>')


def test_prompt_show_cli(tmpdir: TempDir, git_repo: Repo, command: Command) -> None:
    project_dir(tmpdir, git_repo)
    prompts = Path.cwd() / 'prompts'  # cwd, so the expectation matches the resolved project
    prompts.mkdir()
    (prompts / 'review.md').write_text('Review #$PR with $REVIEW\n')
    command.run('prompt', 'show', 'review').check(
        output=f'source: {prompts / "review.md"}\n'
        f'\n'
        f'Review #$PR with $REVIEW\n'
        f'\n'
        f'substitutions:\n'
        f'  $PR = <the pull request number>\n'
        f"  $PR_URL = <the pull request's url>\n"
        f"  $PR_TITLE = <the pull request's title>\n"
        f'  $BASE = <the branch the PR targets>\n'
        f'  $GOAL = <the goal the review runs as>\n'
        f'  $PROJECT = <the project name>\n'
        f'  $REVIEW = {review_step(Claude())}  (--review)',
        logging=action_logs(
            'prompt show', 'chimera.commands.prompt.resolve', {'name': 'review', 'project': None}
        ),
    )


def test_prompt_show_cli_points_at_init_for_a_packaged_template(
    tmpdir: TempDir, git_repo: Repo, command: Command
) -> None:
    project_dir(tmpdir, git_repo)
    holes = '\n'.join(f'  ${hole.name} = {hole.value(Claude())}' for hole in HOLES['pr'])
    command.run('prompt', 'show', 'pr').check(
        output=f'source: {PACKAGED / "pr.md"} (packaged)\n'
        f'  ch prompt init pr copies it into the project to edit\n'
        f'\n{(PACKAGED / "pr.md").read_text().rstrip()}\n'
        f'\nsubstitutions:\n{holes}',
        logging=action_logs(
            'prompt show', 'chimera.commands.prompt.resolve', {'name': 'pr', 'project': None}
        ),
    )
