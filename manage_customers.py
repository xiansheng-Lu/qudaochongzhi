# -*- coding: utf-8 -*-
"""
客户主数据管理脚本

客户主表与台账三列一一对应：客户名称 / 客户名称（主体） / 账户ID。
账户ID为主键，客户简称不唯一，名称差异不建别名列，由机器人按账户ID命中后提示人工确认。

用法:
  python manage_customers.py add <账户ID> <客户名称> <主体名称>
  python manage_customers.py get <账户ID>
  python manage_customers.py list
  python manage_customers.py find <客户名称或主体名称>
  python manage_customers.py import <json路径>
"""
import json
import sys
from pathlib import Path

import database


def _print_row(row: dict) -> None:
    print(f"{row['account_id']} | {row['customer_name']} | {row['entity_name']} | {row['status']} | {row['updated_at']}")


def main() -> None:
    database.init_db()
    args = sys.argv[1:]

    if not args or args[0] in ("-h", "--help", "help"):
        print(__doc__)
        return

    cmd = args[0]
    if cmd == "add":
        if len(args) < 4:
            print("用法: python manage_customers.py add <账户ID> <客户名称> <主体名称>")
            return
        account_id = args[1]
        customer_name = args[2]
        entity_name = " ".join(args[3:]).strip()
        row = database.upsert_customer_account(account_id, customer_name, entity_name)
        print("已录入:")
        _print_row(row)
    elif cmd == "get":
        if len(args) < 2:
            print("用法: python manage_customers.py get <账户ID>")
            return
        row = database.get_customer_account(args[1])
        if row is None:
            print("未找到该账户ID")
            return
        _print_row(row)
    elif cmd == "list":
        rows = database.list_customer_accounts()
        if not rows:
            print("(暂无客户数据)")
            return
        for row in rows:
            _print_row(row)
        print(f"共 {len(rows)} 条")
    elif cmd == "find":
        if len(args) < 2:
            print("用法: python manage_customers.py find <客户名称或主体名称>")
            return
        rows = database.find_customer_accounts_by_name(" ".join(args[1:]))
        if not rows:
            print("未找到匹配客户")
            return
        for row in rows:
            _print_row(row)
        print(f"共 {len(rows)} 条")
    elif cmd == "import":
        if len(args) < 2:
            print("用法: python manage_customers.py import <json路径>")
            return
        path = Path(args[1])
        records = json.loads(path.read_text(encoding="utf-8"))
        count = 0
        for record in records:
            database.upsert_customer_account(
                record["account_id"],
                record["customer_name"],
                record["entity_name"],
                record.get("status", "启用"),
            )
            count += 1
        print(f"已导入 {count} 条客户数据，来源: {path}")
    else:
        print(f"未知命令: {cmd}")
        print(__doc__)


if __name__ == "__main__":
    main()
