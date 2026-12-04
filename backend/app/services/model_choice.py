"""The models a session turn may use. The hub checks every choice against this list; the runtime applies it."""

from dataclasses import dataclass

DEFAULT_MODEL = "claude-haiku-5-5"


@dataclass(frozen=True)
class ModelOption:
    id: str
    label: str


MODEL_OPTIONS: tuple[ModelOption, ...] = (
    ModelOption("claude-haiku-5-5", "Haiku 5.5"),
    ModelOption("claude-sonnet-5-5", "Sonnet 5.5"),
    ModelOption("claude-opus-5-5", "Opus 5.5"),
    ModelOption("claude-fable-5-2", "Fable 5.2"),
)

_IDS = frozenset(option.id for option in MODEL_OPTIONS)


def is_allowed(model: str) -> bool:
    return model in _IDS


def label_for(model: str | None) -> str | None:
    """A reader-friendly name. A turn from before models were chosen has none; those ran on the default."""
    wanted = model or DEFAULT_MODEL
    for option in MODEL_OPTIONS:
        if option.id == wanted:
            return option.label
    return wanted
