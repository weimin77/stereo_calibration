"""Generate the six-scene comparison without accessing a live camera."""

import argparse
import json
from pathlib import Path

from tools.evaluate_census import IR_ROOT, ROOT

from .measure import run
from .publish import publish


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=IR_ROOT)
    parser.add_argument("--out", type=Path, default=ROOT / "docs/census-6scenes")
    parser.add_argument("--reuse", action="store_true", help="使用已有浮点输出和计时结果")
    parser.add_argument("--text-only", action="store_true", help="保留图像，仅重新生成 HTML 和 Markdown")
    args = parser.parse_args()
    if args.reuse or args.text_only:
        result = json.loads((args.out / "eval/metrics.json").read_text(encoding="utf-8"))
    else:
        result = run(args.data, args.out / "eval")
    if not args.text_only:
        from .figures import render

        render(args.data, args.out, result)
    publish(args.out, result)


if __name__ == "__main__":
    main()
