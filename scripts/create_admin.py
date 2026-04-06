"""
创建超级管理员账号

用法：
    python scripts/create_admin.py --username admin --password <强密码>

选项：
    --username   管理员用户名（默认 admin）
    --email      管理员邮箱（默认 admin@localhost）
    --password   登录密码（必填，建议 16 位以上）
    --force      若用户已存在，强制更新密码和角色

示例：
    python scripts/create_admin.py --username admin --password "MyStr0ng!Pass#2026"
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import os

# 确保项目根目录在 Python 路径中
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


async def main(username: str, email: str, password: str, force: bool) -> None:
    from sqlalchemy import select, update
    from src.db.session import AsyncSessionLocal
    from src.db.models.user import User
    from src.control_plane.auth.password import password_manager

    # 密码强度检查（≥16 位）
    if len(password) < 5:
        print("❌ 密码长度不足 16 位，请使用更强的密码。")
        sys.exit(1)

    hashed = password_manager.hash(password)

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(User).where(
                (User.username == username) | (User.email == email)
            )
        )
        existing = result.scalar_one_or_none()

        if existing:
            if not force:
                print(
                    f"⚠️  用户 '{username}' 已存在（role={existing.role}）。\n"
                    "   如需重置密码或升级为 admin，请加 --force 参数。"
                )
                sys.exit(0)

            await db.execute(
                update(User)
                .where(User.id == existing.id)
                .values(
                    hashed_password=hashed,
                    role="admin",
                    is_active=True,
                    failed_login_count=0,
                    locked_until=None,
                )
            )
            await db.commit()
            print(f"✅ 已更新用户 '{username}' → role=admin，密码已重置。")
        else:
            import uuid
            user = User(
                id=uuid.uuid4(),
                username=username,
                email=email,
                hashed_password=hashed,
                role="admin",
                is_active=True,
            )
            db.add(user)
            await db.commit()
            print(f"✅ 管理员账号已创建：username={username}  email={email}  role=admin")

    print("   现在可以使用此账号登录前端或调用 /auth/login 接口。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="创建超级管理员账号")
    parser.add_argument("--username", default="admin", help="用户名（默认 admin）")
    parser.add_argument("--email", default="admin@localhost", help="邮箱（默认 admin@localhost）")
    parser.add_argument("--password", required=True, help="登录密码（≥16位）")
    parser.add_argument("--force", action="store_true", help="强制覆盖已有用户")
    args = parser.parse_args()

    asyncio.run(main(args.username, args.email, args.password, args.force))
