"""外部スキル候補スペック (担当C)。gap=埋める能力、burden=現在の手間分/週[推定]、
harness=架空データのみの隔離試験コード。"""
SPECS = [
    dict(name="toolz-itertoolz", repo="pytoolz/toolz", entry="toolz/itertoolz.py",
         gap="iterable pipeline utilities", burden=60, automation=0.7,
         harness="from toolz.itertoolz import sliding_window, unique\n"
                 "print(list(sliding_window(2, [1, 2, 3])))\n"
                 "print(list(unique([1, 1, 2, 2, 3])))\n"),
    dict(name="jmespath-lexer", repo="jmespath/jmespath.py",
         entry="jmespath/lexer.py", gap="json query lexer", burden=30,
         automation=0.5,
         harness="from jmespath.lexer import Lexer\n"
                 "print([t['type'] for t in Lexer().tokenize('a.b[0]')])\n"),
    dict(name="humanize-time", repo="python-humanize/humanize",
         entry="src/humanize/time.py", gap="human readable time digest",
         burden=45, automation=0.6,
         harness="from humanize.time import precisedelta\n"
                 "print(precisedelta(3661))\n"),
    dict(name="wcwidth", repo="jquast/wcwidth", entry="wcwidth/__init__.py",
         gap="terminal text width for UI", burden=40, automation=0.6,
         harness="from wcwidth import wcswidth\nprint(wcswidth('ab'))\n"),
    dict(name="intervaltree", repo="chaimleib/intervaltree",
         entry="intervaltree/intervaltree.py", gap="schedule overlap check",
         burden=50, automation=0.7,
         harness="from intervaltree import IntervalTree\n"
                 "t = IntervalTree.from_tuples([(1, 3), (5, 8)])\n"
                 "print(len(t[2]))\n"),
    dict(name="funcy-seqs", repo="Suor/funcy", entry="funcy/seqs.py",
         gap="functional sequence utilities", burden=40, automation=0.5,
         harness="from funcy.seqs import remove\n"
                 "print(list(remove(lambda x: x % 2, [1, 2, 3, 4])))\n"),
    dict(name="semver", repo="python-semver/python-semver",
         entry="src/semver/version.py", gap="version pin comparison",
         burden=20, automation=0.6,
         harness="from semver.version import Version\n"
                 "print(Version.parse('1.2.3') < Version.parse('1.3.0'))\n"),
    dict(name="cachetools", repo="tkem/cachetools",
         entry="src/cachetools/__init__.py", gap="bounded cache",
         burden=30, automation=0.6,
         harness="from cachetools import LRUCache\n"
                 "c = LRUCache(maxsize=2)\nc['a'] = 1\nprint(c['a'])\n"),
    dict(name="croniter", repo="pallets-eco/croniter",
         entry="src/croniter/croniter.py", gap="cron schedule parsing",
         burden=60, automation=0.8, harness=""),
    dict(name="more-itertools", repo="more-itertools/more-itertools",
         entry="more_itertools/more.py", gap="iterable utilities",
         burden=60, automation=0.7, harness=""),
    dict(name="tabulate", repo="astanin/python-tabulate",
         entry="tabulate/__init__.py", gap="text table formatting",
         burden=45, automation=0.7, harness=""),
    dict(name="slugify", repo="un33k/python-slugify",
         entry="slugify/slugify.py", gap="slug generation",
         burden=15, automation=0.5, harness=""),
    dict(name="mistune-util", repo="lepture/mistune",
         entry="src/mistune/util.py", gap="markdown utilities",
         burden=30, automation=0.5, harness=""),
    dict(name="boltons-strutils", repo="mahmoud/boltons",
         entry="boltons/strutils.py", gap="string utilities",
         burden=40, automation=0.5, harness=""),
    dict(name="sortedcontainers", repo="grantjenks/python-sortedcontainers",
         entry="src/sortedcontainers/sortedlist.py", gap="sorted container",
         burden=30, automation=0.6, harness=""),
    dict(name="tenacity", repo="jd/tenacity", entry="tenacity/__init__.py",
         gap="retry logic", burden=50, automation=0.7, harness=""),
    dict(name="toolz-dicttoolz", repo="pytoolz/toolz", entry="toolz/dicttoolz.py",
         gap="dict transformation utilities", burden=40, automation=0.6,
         harness="from toolz.dicttoolz import assoc, dissoc\n"
                 "print(assoc({'a': 1}, 'b', 2))\n"
                 "print(dissoc({'a': 1, 'b': 2}, 'b'))\n"),
    dict(name="boltons-mathutils", repo="mahmoud/boltons",
         entry="boltons/mathutils.py", gap="math utilities",
         burden=20, automation=0.5,
         harness="from boltons.mathutils import clamp\n"
                 "print(clamp(15, 0, 10))\n"),
    dict(name="boltons-iterutils", repo="mahmoud/boltons",
         entry="boltons/iterutils.py", gap="iterable utilities",
         burden=40, automation=0.6,
         harness="from boltons.iterutils import chunked\n"
                 "print(chunked([1, 2, 3, 4, 5], 2))\n"),
    dict(name="funcy-colls", repo="Suor/funcy", entry="funcy/colls.py",
         gap="collection utilities", burden=40, automation=0.6,
         harness="from funcy.colls import group_by\n"
                 "print(group_by(lambda x: x % 2, [1, 2, 3, 4]))\n"),
    dict(name="idna-core", repo="kjd/idna", entry="idna/core.py",
         gap="international domain encoding", burden=10, automation=0.5,
         harness="from idna.core import encode\n"
                 "print(encode('example.com'))\n"),
    dict(name="rich-cells", repo="Textualize/rich", entry="rich/cells.py",
         gap="terminal cell width for UI", burden=40, automation=0.6,
         harness="from rich.cells import cell_len\nprint(cell_len('abc'))\n"),
    dict(name="markupsafe", repo="pallets/markupsafe",
         entry="src/markupsafe/__init__.py", gap="html escaping",
         burden=20, automation=0.6,
         harness="from markupsafe import escape\nprint(escape('<a>'))\n"),
    dict(name="dateutil-relativedelta", repo="dateutil/dateutil",
         entry="src/dateutil/relativedelta.py", gap="calendar arithmetic",
         burden=50, automation=0.7,
         harness="from dateutil.relativedelta import relativedelta\n"
                 "print(relativedelta(months=1).months)\n"),
    dict(name="intervaltree-interval", repo="chaimleib/intervaltree",
         entry="intervaltree/interval.py", gap="interval value type",
         burden=20, automation=0.5,
         harness="from intervaltree.interval import Interval\n"
                 "print(Interval(1, 3).length())\n"),
]
