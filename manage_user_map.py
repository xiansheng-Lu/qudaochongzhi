# -*- coding: utf-8 -*-
"""
userid → 姓名 映射管理脚本

企微 AI 机器人消息帧只带 userid、不带姓名，本地维护映射表后，
回执与 Excel 工单中的「发起人」会显示姓名而非 userid。

用法:
  python manage_user_map.py add <userid> <姓名>   录入或更新一条映射
  python manage_user_map.py list                   列出所有映射
  python manage_user_map.py del <userid>           删除一条映射

userid 可从机器人回执（未收录时显示的那串字符）或 bot_run.log 中获取。
"""
import sys

import database


def main() -> None:
    database.init_db()
    args = sys.argv[1:]

    if not args or args[0] in ("-h", "--help", "help"):
        print(__doc__)
        return

    cmd = args[0]
    if cmd == "add":
        if len(args) < 3:
            print("用法: python manage_user_map.py add <userid> <姓名>")
            return
        userid = args[1]
        name = " ".join(args[2:]).strip()
        if not name:
            print("姓名不能为空")
            return
        database.set_user_name(userid, name)
        print(f"已录入: {userid}  →  {name}")
    elif cmd == "list":
        rows = database.list_user_map()
        if not rows:
            print("(暂无映射)")
            return
        for r in rows:
            print(f"{r['userid']}  →  {r['name']}   ({r['updated_at']})")
    elif cmd == "del":
        if len(args) < 2:
            print("用法: python manage_user_map.py del <userid>")
            return
        database.delete_user_map(args[1])
        print(f"已删除: {args[1]}")
    else:
        print(f"未知命令: {cmd}")
        print(__doc__)


if __name__ == "__main__":
    main()
