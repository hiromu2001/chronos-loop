"""DOM-01 Seven-Domain Adapter Suite (Public Core)。"""
from .adapters import (
    ADAPTER_CLASSES,
    DOMAIN_IDS,
    CareerAdapter,
    RoutineAdapter,
    HobbyAdapter,
    ResearchAdapter,
    DevAdapter,
    PersonalDevAdapter,
    DOMAIN_ALIASES,
    canonical_domain_id,
    ScheduleAdapter,
    StudyAdapter,
    all_adapters,
    get_adapter,
)
from .config_loader import (
    DomainConfig, DomainConfigError, THRESHOLD_SPECS,
    default_domain_config_dict, load_domain_config, parse_domain_config,
)
from .base import (
    ActionProposal,
    DomainAdapter,
    Observation,
    backlog_priority,
    deadline_plan,
    floor_guard,
    free_slots,
    goal_gap,
    progress_drift,
    total_cost,
)

__all__ = [
    "ADAPTER_CLASSES", "DOMAIN_IDS", "DevAdapter", "DOMAIN_ALIASES", "canonical_domain_id", "ActionProposal", "CareerAdapter",
    "RoutineAdapter", "DomainAdapter", "HobbyAdapter", "ResearchAdapter",
    "Observation", "PersonalDevAdapter", "ScheduleAdapter", "StudyAdapter",
    "all_adapters", "DomainConfig", "DomainConfigError", "THRESHOLD_SPECS",
    "default_domain_config_dict", "load_domain_config", "parse_domain_config",
    "backlog_priority", "deadline_plan", "floor_guard",
    "free_slots", "get_adapter", "goal_gap", "progress_drift", "total_cost",
]
