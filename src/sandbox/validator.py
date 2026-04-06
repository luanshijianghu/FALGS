"""
AST 技能代码验证器 — 四项安全检查
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Optional

# 黑名单导入模块
_BLACKLIST_IMPORTS = {
    "os", "sys", "subprocess", "shutil", "socket", "ftplib",
    "urllib", "http", "requests", "httpx", "aiohttp",
    "pickle", "marshal", "shelve", "dill",
    "ctypes", "cffi", "importlib",
    "threading", "multiprocessing", "concurrent",
    "signal", "resource",
    "builtins",
}

# 禁止使用的函数名
_BLACKLIST_FUNCTIONS = {
    "eval", "exec", "compile", "__import__",
    "open", "input", "print",  # print 允许 → 通过白名单开放
    "breakpoint", "exit", "quit",
    "vars", "locals", "globals", "dir",
}

# 禁止的属性访问（防止通过 __class__.__bases__ 逃逸）
_BLACKLIST_ATTRS = {
    "__class__", "__bases__", "__subclasses__", "__mro__",
    "__globals__", "__builtins__", "__code__",
    "__import__", "__loader__", "__spec__",
}

# 危险调用模式
_DANGEROUS_CALL_NAMES = {"system", "popen", "spawn", "fork", "execve", "execl"}


@dataclass
class ValidationResult:
    is_safe: bool
    issues: list[str]


class SkillValidator:
    """
    AST 静态分析器，执行四项安全检查：
    1. 黑名单导入检测
    2. 禁止函数调用检测
    3. 危险属性访问检测
    4. 危险调用模式检测
    """

    def validate(self, code: str, allowed_modules: list[str] | None = None) -> ValidationResult:
        issues: list[str] = []
        allowed = set(allowed_modules or [])

        try:
            tree = ast.parse(code)
        except SyntaxError as e:
            return ValidationResult(is_safe=False, issues=[f"语法错误: {e}"])

        for node in ast.walk(tree):
            # 检查 1：黑名单导入
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                module = ""
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        module = alias.name.split(".")[0]
                        if module in _BLACKLIST_IMPORTS and module not in allowed:
                            issues.append(f"禁止导入模块: {module}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    module = node.module.split(".")[0]
                    if module in _BLACKLIST_IMPORTS and module not in allowed:
                        issues.append(f"禁止导入模块: {module}")

            # 检查 2：禁止函数调用
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    if node.func.id in _BLACKLIST_FUNCTIONS:
                        # print 在白名单中允许
                        if node.func.id != "print" or "print" not in allowed:
                            issues.append(f"禁止调用函数: {node.func.id}")
                elif isinstance(node.func, ast.Attribute):
                    if node.func.attr in _DANGEROUS_CALL_NAMES:
                        issues.append(f"危险调用模式: .{node.func.attr}()")

            # 检查 3：危险属性访问
            elif isinstance(node, ast.Attribute):
                if node.attr in _BLACKLIST_ATTRS:
                    issues.append(f"禁止属性访问: .{node.attr}")

        is_safe = len(issues) == 0
        return ValidationResult(is_safe=is_safe, issues=issues)
