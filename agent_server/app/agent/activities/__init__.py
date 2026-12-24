"""Stateful, session-isolated learning and entertainment activities."""

from .base import ActivityError, StagedActivity
from .english import EnglishPractice
from .idiom import IdiomGame
from .knowledge import KnowledgeQuiz
from .poetry import PoetryRecitation
from .riddle import RiddleGame
from .story import StoryAdventure

ACTIVITY_TOOLS = {
    "poetry_recite": PoetryRecitation,
    "idiom_game": IdiomGame,
    "english_roleplay": EnglishPractice,
    "story_adventure": StoryAdventure,
    "riddle_game": RiddleGame,
    "knowledge_quiz": KnowledgeQuiz,
}

__all__ = [
    "ACTIVITY_TOOLS",
    "ActivityError",
    "EnglishPractice",
    "IdiomGame",
    "KnowledgeQuiz",
    "PoetryRecitation",
    "RiddleGame",
    "StagedActivity",
    "StoryAdventure",
]
