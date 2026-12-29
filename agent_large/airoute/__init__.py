"""T5 外部AI・資源 (AIR-01〜03)。実外部AI呼び出しはせず実行器を注入する。

モデル選択 (profile / selection / adapters / workflow) もここから公開する。
未登録アダプター・未確認接続では外部実行せず保留するのが既定。
"""
from .adapters import (AdapterEntry, AdapterRegistry, DefinitiveUnavailable,
                       ExecutorResult, RateLimited, REASON_CODES,
                       RUNTIME_STATUSES, UnknownResultError)
from .consent import (CONSENT_KINDS, FAMILIES, grant_consent,
                      invalidate_consent, parse_host_consent,
                      revoke_consent, valid_grants)
from .discovery import (KNOWN_CLIS, KnownCli, detect_clis,
                        selected_families)
from .config import (ConfigError, ModelSpec, RoutingPolicy, TaskRoute,
                     default_policy, default_policy_dict, load_policy,
                     policy_from_dict, policy_to_dict, verify_model_ids)
from .dialogue import (DialogueEngine, DialogueHeld, DialogueResult,
                       Participant, Utterance,
                       extract_summary)
from .profile import (ALL_ROLES, CORE_ROLES, EXTRA_ROLES, MUSE_TARGET,
                      ProfileError, ProfileStore, RevisionConflict,
                      execution_plan, muse_enabled, same_model,
                      to_routing_policy_dict,
                      validate_profile)
from .resources import (AllocationDecision, ExpiryPlan, Resource, ResourcePool,
                        parse_time)
from .router import Attempt, ExecutorError, RateLimitError, RouteOutcome, Router
from .selection import (apply_recommendation, recommend,
                        validate_recommendation)
from .store import (BacklogEntry, RereviewBacklog, TranscriptRecord,
                    TranscriptStore)
from .workflow import StageWorkflow

__all__ = [
    "ALL_ROLES", "CORE_ROLES", "EXTRA_ROLES", "MUSE_TARGET",
    "RUNTIME_STATUSES", "REASON_CODES", "CONSENT_KINDS", "FAMILIES",
    "KNOWN_CLIS", "KnownCli",
    "AdapterEntry", "AdapterRegistry", "AllocationDecision", "Attempt",
    "BacklogEntry", "ConfigError", "DefinitiveUnavailable",
    "DialogueEngine", "DialogueHeld", "DialogueResult", "ExecutorError",
    "ExecutorResult", "ExpiryPlan", "ModelSpec", "Participant",
    "ProfileError", "ProfileStore", "RateLimited", "RateLimitError",
    "RereviewBacklog", "Resource", "ResourcePool", "RevisionConflict",
    "RouteOutcome", "Router", "RoutingPolicy", "StageWorkflow",
    "TaskRoute", "TranscriptRecord", "TranscriptStore",
    "UnknownResultError", "Utterance",
    "apply_recommendation", "default_policy", "default_policy_dict",
    "detect_clis", "execution_plan", "extract_summary", "grant_consent",
    "invalidate_consent", "load_policy", "muse_enabled", "parse_host_consent",
    "parse_time", "revoke_consent", "selected_families", "valid_grants",
    "policy_from_dict", "policy_to_dict", "recommend", "same_model",
    "to_routing_policy_dict", "validate_profile",
    "validate_recommendation", "verify_model_ids",
]
