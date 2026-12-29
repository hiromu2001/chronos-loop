"""T5 外部AI・資源 (AIR-01〜03)。実外部AI呼び出しはせず実行器を注入する。"""
from .config import (ConfigError, ModelSpec, RoutingPolicy, TaskRoute,
                     default_policy, default_policy_dict, load_policy,
                     policy_from_dict, policy_to_dict, verify_model_ids)
from .dialogue import (DialogueEngine, DialogueResult, Participant, Utterance,
                       extract_summary)
from .resources import (AllocationDecision, ExpiryPlan, Resource, ResourcePool,
                        parse_time)
from .router import Attempt, ExecutorError, RateLimitError, RouteOutcome, Router
from .store import (BacklogEntry, RereviewBacklog, TranscriptRecord,
                    TranscriptStore)

__all__ = [
    "AllocationDecision", "Attempt", "BacklogEntry", "ConfigError",
    "DialogueEngine", "DialogueResult", "ExecutorError", "ExpiryPlan",
    "ModelSpec", "Participant", "RateLimitError", "RereviewBacklog",
    "Resource", "ResourcePool", "RouteOutcome", "Router", "RoutingPolicy",
    "TaskRoute", "TranscriptRecord", "TranscriptStore", "Utterance",
    "default_policy", "default_policy_dict", "extract_summary", "load_policy",
    "parse_time", "policy_from_dict", "policy_to_dict", "verify_model_ids",
]
