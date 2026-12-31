"""程式入口：python -m guard 或 ChewingGuard.bat 啟動 V1.0 工作台。"""

from __future__ import annotations


def main() -> int:
    from guard.app import main as run

    return run()


if __name__ == "__main__":
    raise SystemExit(main())
