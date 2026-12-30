"""PUB-01 公開基盤・個人情報隔離。

Public Core 走査、履歴なしクリーン抽出、公開パッケージ生成を行う。
固有名詞は Private Overlay 設定（PublishConfig）から注入する。
公開・push・外部送信の経路は持たない。
"""
from .extractor import (ExtractionRefused, ExtractionResult, extract_clean,
                        rollback_extraction)
from .package import (PackageResult, PublishRefused, TestSuiteResult,
                      aggregate_test_results, build_public_package,
                      publish, publish_gate)
from .scanner import (CommitInfo, Finding, PublishConfig, ScanReport,
                      is_noreply_identity, read_git_history,
                      scan_commit_metadata, scan_git_history,
                      scan_signing_identity, scan_text, scan_tree)

__all__ = [
    "CommitInfo", "ExtractionRefused", "ExtractionResult", "Finding",
    "PackageResult", "is_noreply_identity", "read_git_history",
    "scan_commit_metadata", "scan_git_history", "scan_signing_identity",
    "PublishConfig", "PublishRefused", "ScanReport", "TestSuiteResult",
    "aggregate_test_results", "build_public_package", "extract_clean",
    "publish", "publish_gate", "rollback_extraction", "scan_text",
    "scan_tree",
]
