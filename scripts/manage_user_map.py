# -*- coding: utf-8 -*-
"""
userid → 姓名 映射管理脚本（user_map.json，与台账同目录）

企微 AI 机器人消息帧只带 userid、不带姓名；首次使用由用户回复姓名自助登记。

用法:
  python scripts/manage_user_map.py add <userid> <姓名>   录入或更新一条映射
  python scripts/manage_user_map.py list                   列出所有映射
  python scripts/manage_user_map.py del <userid>           删除一条映射

userid 可从 bot_run.log 中获取。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ledger import user_store


def main() -> None:
    args = sys.argv[1:]

    if not args or args[0] in ("-h", "--help", "help"):
        print(__doc__)
        return

    cmd = args[0]
    if cmd == "add":
        if len(args) < 3:
            print("用法: python scripts/manage_user_map.py add <userid> <姓名>")
            return
        userid = args[1]
        name = " ".join(args[2:]).strip()
        if not name:
            print("姓名不能为空")
            return
        user_store.set_user_name(userid, name)
        print(f"已录入: {userid}  →  {name}")
    elif cmd == "list":
        rows = user_store.list_user_map()
        if not rows:
            print("(暂无映射)")
            return
        for r in rows:
            print(f"{r['userid']}  →  {r['name']}   ({r['updated_at']})")
    elif cmd == "del":
        if len(args) < 2:
            print("用法: python scripts/manage_user_map.py del <userid>")
            return
        user_store.delete_user_map(args[1])
        print(f"已删除: {args[1]}")
    else:
        print(f"未知命令: {cmd}")
        print(__doc__)


if __name__ == "__main__":
    main()
