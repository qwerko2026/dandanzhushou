# -*- coding: utf-8 -*-
"""基于角色的最小权限访问控制（RBAC）。

两种角色：
- standard（默认）：可执行自动化、管理自己的任务；不能删除凭据、不能导出凭据、
  不能开关 API、不能永久删除文件；
- admin：全部权限。敏感操作（凭据删除/导出、API 管理、清空数据）需要管理员。
"""
from __future__ import annotations

from dandanzhushou.security import audit

# 权限 -> 默认角色是否拥有
PERMISSIONS = {
    "task.run":            {"standard", "admin"},
    "task.edit":           {"standard", "admin"},
    "task.import_export":  {"standard", "admin"},
    "file.delete_trash":   {"standard", "admin"},
    "file.delete_permanent": {"admin"},
    "vault.read":          {"standard", "admin"},
    "vault.write":         {"standard", "admin"},
    # 删除是不可逆的数据销毁：与导出/清空同级，收归管理员（最小权限）
    "vault.delete":        {"admin"},
    "vault.export":        {"admin"},
    "vault.clear":         {"admin"},
    "api.manage":          {"admin"},
    "settings.security":   {"admin"},
    "data.clear":          {"admin"},
}

ROLE_LABELS = {"standard": "标准用户（推荐，最小权限）", "admin": "管理员"}


class PermissionError_(Exception):
    """权限不足（自定义以便与内置 PermissionError 区分）。"""


def has_permission(role: str, permission: str) -> bool:
    roles = PERMISSIONS.get(permission)
    if roles is None:
        return False
    return role in roles


def require(role: str, permission: str) -> None:
    """权限校验；不通过则审计并拒绝。"""
    if not has_permission(role, permission):
        audit.record("PERMISSION_DENIED", category=permission,
                     extra={"role": role, "success": False})
        raise PermissionError_(
            f"当前角色「{ROLE_LABELS.get(role, role)}」无权执行此操作（{permission}），"
            "请在设置中切换到管理员角色。"
        )
