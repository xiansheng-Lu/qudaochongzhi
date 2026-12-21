# -*- coding: utf-8 -*-
"""
客户映射管理脚本（读写台账工作簿的「客户映射」页）

账户ID为主键，对应 客户简称 / 主体名称。运营也可直接在 Excel「客户映射」页
手工新增或修改，系统登记与回执核验时会自动累计（只补空、不覆盖已有值）。

用法:
  python scripts/manage_customers.py add <账户ID> <客户名称> <主体名称>
  python scripts/manage_customers.py get <账户ID>
  python scripts/manage_customers.py list
  python scripts/manage_customers.py find <客户名称或主体名称>
  python scripts/manage_customers.py import <json路径>
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ledger import excel_store


def _print_row(row: dict) -> None:
    print(
        f"{row['account_id']} | {row['customer_name']} | {row['entity_name']}"
        f" | {row['source']} | {row['updated_at']}"
    )


def main() -> None:
    args = sys.argv[1:]

    if not args or args[0] in ("-h", "--help", "help"):
        print(__doc__)
        return

    excel_store.ensure_workbook()
    cmd = args[0]
    if cmd == "add":
        if len(args) < 4:
            print("用法: python scripts/manage_customers.py add <账户ID> <客户名称> <主体名称>")
            return
        account_id = args[1]
        customer_name = args[2]
        entity_name = " ".join(args[3:]).strip()
        row = excel_store.upsert_customer_account(account_id, customer_name, entity_name, source="人工")
        print("已录入:")
        _print_row(row)
    elif cmd == "get":
        if len(args) < 2:
            print("用法: python scripts/manage_customers.py get <账户ID>")
            return
        row = excel_store.get_customer_account(args[1])
        if row is None:
            print("未找到该账户ID")
            return
        _print_row(row)
    elif cmd == "list":
        rows = excel_store.list_customer_accounts()
        if not rows:
            print("(暂无客户映射)")
            return
        for row in rows:
            _print_row(row)
        print(f"共 {len(rows)} 条")
    elif cmd == "find":
        if len(args) < 2:
            print("用法: python scripts/manage_customers.py find <客户名称或主体名称>")
            return
        rows = excel_store.find_customer_accounts_by_name(" ".join(args[1:]))
        if not rows:
            print("未找到匹配客户")
            return
        for row in rows:
            _print_row(row)
        print(f"共 {len(rows)} 条")
    elif cmd == "import":
        if len(args) < 2:
            print("用法: python scripts/manage_customers.py import <json路径>")
            return
        path = Path(args[1])
        records = json.loads(path.read_text(encoding="utf-8"))
        count = 0
        for record in records:
            excel_store.upsert_customer_account(
                record["account_id"],
                record["customer_name"],
                record["entity_name"],
                source=record.get("source") or "导入",
            )
            count += 1
        print(f"已导入 {count} 条客户数据，来源: {path}")
    else:
        print(f"未知命令: {cmd}")
        print(__doc__)


if __name__ == "__main__":
    main()
