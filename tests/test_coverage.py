import re
import tomllib
from pathlib import Path

from testfixtures import compare

ROOT = Path(__file__).parent.parent

PRAGMA = re.compile(r'#\s*pragma[:\s]?\s*no\s*(?:cover|branch)', re.IGNORECASE)
"""
Coverage's own default exclusion comments, for a line and for a branch.
"""

SCANNED = ('src', 'tests', 'docs', 'agent-docs')


def _sources() -> list[Path]:
    return sorted([*ROOT.glob('*.py'), *(p for top in SCANNED for p in (ROOT / top).rglob('*.py'))])


class TestNoCoverageExclusions:
    def test_no_line_opts_out_but_the_main_guard(self) -> None:
        compare(
            [
                (str(path.relative_to(ROOT)), line[: match.start()].strip())
                for path in _sources()
                for line in path.read_text().split('\n')
                if (match := PRAGMA.search(line))
            ],
            expected=[('src/chimera/__main__.py', "if __name__ == '__main__':")],
        )

    def test_the_config_excludes_nothing(self) -> None:
        # pinned whole, so an exclude_lines, omit or plugin can't arrive in passing
        config = tomllib.loads((ROOT / 'pyproject.toml').read_text())
        compare(config['tool']['coverage'], expected={'run': {'source': ['chimera', 'tests']}})

    def test_no_other_file_configures_coverage(self) -> None:
        # coverage reads these before pyproject.toml
        compare(
            [name for name in ('.coveragerc', 'setup.cfg', 'tox.ini') if (ROOT / name).exists()],
            expected=[],
        )
