"""Reviewed English role-play scripts and graded vocabulary for phase two.

The scripts are deliberately short and deterministic: the server owns the
unfinished step and its translation, while the model/voice layer only speaks
the returned prompt.  No pronunciation score is produced by this data.
"""
from __future__ import annotations

SCENARIOS: dict[str, dict] = {
    "restaurant": {
        "title": "餐厅点餐",
        "role": "服务员",
        "goal": "完成点餐",
        "aliases": ("点餐", "餐厅", "饭店", "restaurant"),
        "steps": [
            {
                "prompt": "Hello! What would you like to order?",
                "translation": "你好！你想点些什么？",
                "accept": ("i want", "i'd like", "i would like", "can i have", "order", "hamburger", "noodles", "rice", "dumpling", "pizza", "sandwich", "soup", "milk", "bread", "chicken", "fish"),
                "hint": "可以说：I'd like some noodles, please.",
                "example": "I'd like some noodles, please.",
            },
            {
                "prompt": "Sure. Would you like something to drink?",
                "translation": "好的。你想来点喝的吗？",
                "accept": ("water", "tea", "juice", "milk", "coffee", "cola", "nothing", "no thanks", "no, thanks", "no thank you"),
                "hint": "可以说：A glass of water, please. 或者 No, thanks.",
                "example": "A glass of water, please.",
            },
            {
                "prompt": "Great. Anything else?",
                "translation": "好的。还要别的吗？",
                "accept": ("no", "nothing", "that's all", "that is all", "thanks", "thank you", "yes", "please"),
                "hint": "可以说：No, that's all. Thank you.",
                "example": "No, that's all. Thank you.",
            },
        ],
    },
    "shopping": {
        "title": "购物买牛奶",
        "role": "店员",
        "goal": "买到想要的东西",
        "aliases": ("购物", "买东西", "买牛奶", "买东西", "shopping"),
        "steps": [
            {
                "prompt": "Hello! Can I help you?",
                "translation": "你好！需要我帮忙吗？",
                "accept": ("i want", "i'd like", "i would like", "milk", "buy", "looking for", "need", "bread", "apple"),
                "hint": "可以说：I want some milk, please.",
                "example": "I want some milk, please.",
            },
            {
                "prompt": "Sure. A small bottle or a big bottle?",
                "translation": "好的。你要小瓶还是大瓶？",
                "accept": ("small", "big", "large", "bottle", "that one", "this one", "please"),
                "hint": "可以说：A small bottle, please.",
                "example": "A small bottle, please.",
            },
            {
                "prompt": "Anything else?",
                "translation": "还需要别的吗？",
                "accept": ("no", "nothing", "that's all", "thanks", "thank you", "yes", "please"),
                "hint": "可以说：No, that's all. Thank you.",
                "example": "No, that's all. Thank you.",
            },
        ],
    },
    "campus": {
        "title": "校园问路",
        "role": "同学",
        "goal": "问路",
        "aliases": ("校园", "学校", "campus"),
        "steps": [
            {
                "prompt": "Hi! Are you looking for something on campus?",
                "translation": "你好！你在校园里找什么地方吗？",
                "accept": ("library", "classroom", "playground", "canteen", "looking for", "where", "need", "find"),
                "hint": "可以说：I'm looking for the library.",
                "example": "I'm looking for the library.",
            },
            {
                "prompt": "It's next to the classroom building. Do you see it?",
                "translation": "它在教学楼旁边。你看到了吗？",
                "accept": ("yes", "no", "thank", "see", "where", "ok", "okay"),
                "hint": "可以说：Yes, I see it. Thank you.",
                "example": "Yes, I see it. Thank you.",
            },
        ],
    },
    "directions": {
        "title": "街头问路",
        "role": "路人",
        "goal": "问路和道谢",
        "aliases": ("问路", "指路", "directions"),
        "steps": [
            {
                "prompt": "Hello! You look new here. Can I help you?",
                "translation": "你好！你看起来是第一次来。需要帮忙吗？",
                "accept": ("where is", "how can i get", "how do i get", "station", "hospital", "park", "look for", "looking for"),
                "hint": "可以说：Excuse me, where is the station?",
                "example": "Excuse me, where is the station?",
            },
            {
                "prompt": "Go straight and turn left. It's near the park.",
                "translation": "直走再左转，就在公园附近。",
                "accept": ("thank", "thanks", "how far", "i see", "ok", "okay", "got it"),
                "hint": "可以说：Thank you very much.",
                "example": "Thank you very much.",
            },
        ],
    },
    "self_intro": {
        "title": "英语自我介绍",
        "role": "新朋友",
        "goal": "介绍自己",
        "aliases": ("自我介绍", "self intro", "self-intro", "介绍自己"),
        "steps": [
            {
                "prompt": "Hello! Nice to meet you. What's your name?",
                "translation": "你好！很高兴认识你。你叫什么名字？",
                "accept": ("my name is", "i'm", "i am", "name", "call me"),
                "hint": "可以说：My name is Xiaoming.",
                "example": "My name is Xiaoming.",
            },
            {
                "prompt": "Nice to meet you! How old are you?",
                "translation": "很高兴认识你！你几岁了？",
                "accept": ("i'm", "i am", "years old", "year old"),
                "hint": "可以说：I'm ten years old.",
                "example": "I'm ten years old.",
            },
            {
                "prompt": "What do you like doing?",
                "translation": "你喜欢做什么？",
                "accept": ("i like", "i enjoy", "reading", "playing", "drawing", "swimming", "running", "basketball", "books", "music"),
                "hint": "可以说：I like reading books.",
                "example": "I like reading books.",
            },
        ],
    },
    "airport": {
        "title": "机场值机",
        "role": "机场工作人员",
        "goal": "完成登机手续",
        "aliases": ("机场", "airport", "值机"),
        "steps": [
            {
                "prompt": "Good morning! May I see your ticket, please?",
                "translation": "早上好！可以看一下你的票吗？",
                "accept": ("here", "ticket", "here you are", "here it is", "sure", "yes", "please"),
                "hint": "可以说：Here is my ticket.",
                "example": "Here is my ticket.",
            },
            {
                "prompt": "Thank you. How many bags are you checking in?",
                "translation": "谢谢。你要托运几件行李？",
                "accept": ("one", "two", "three", "bag", "bags", "no bags", "none", "this one"),
                "hint": "可以说：One bag, please.",
                "example": "One bag, please.",
            },
            {
                "prompt": "Here is your boarding pass. Have a nice flight!",
                "translation": "这是你的登机牌。祝你旅途愉快！",
                "accept": ("thank", "thanks", "bye", "goodbye", "ok", "okay"),
                "hint": "可以说：Thank you very much.",
                "example": "Thank you very much.",
            },
        ],
    },
    "interview": {
        "title": "英语小面试",
        "role": "面试官",
        "goal": "回答面试问题，结束后再点评",
        "aliases": ("面试", "interview"),
        "steps": [
            {
                "prompt": "Welcome! Please introduce yourself.",
                "translation": "欢迎！请介绍一下你自己。",
                "accept": ("my name is", "i'm", "i am", "name", "hello", "good morning"),
                "hint": "可以说：My name is... I am a student.",
                "example": "My name is Mingming. I am a student.",
            },
            {
                "prompt": "What is your favourite subject?",
                "translation": "你最喜欢的科目是什么？",
                "accept": ("favourite", "favorite", "subject", "math", "maths", "english", "science", "music", "art", "pe", "chinese"),
                "hint": "可以说：My favourite subject is science.",
                "example": "My favourite subject is science.",
            },
            {
                "prompt": "Why do you want to join our club?",
                "translation": "你为什么想加入我们的社团？",
                "accept": ("because", "i like", "i want", "interested", "learn", "help", "friend", "join"),
                "hint": "可以说：Because I like science and want to learn more.",
                "example": "Because I like science and want to learn more.",
            },
        ],
    },
}

VOCABULARY: tuple[dict, ...] = (
    {"word": "apple", "zh": "苹果", "level": "easy", "example": "I eat an apple."},
    {"word": "milk", "zh": "牛奶", "level": "easy", "example": "I drink milk."},
    {"word": "book", "zh": "书", "level": "easy", "example": "This is my book."},
    {"word": "water", "zh": "水", "level": "easy", "example": "Please give me some water."},
    {"word": "rice", "zh": "米饭", "level": "easy", "example": "We have rice for lunch."},
    {"word": "friend", "zh": "朋友", "level": "easy", "example": "My friend is kind."},
    {"word": "school", "zh": "学校", "level": "easy", "example": "I go to school."},
    {"word": "teacher", "zh": "老师", "level": "easy", "example": "Our teacher reads stories."},
    {"word": "family", "zh": "家庭", "level": "easy", "example": "I love my family."},
    {"word": "animal", "zh": "动物", "level": "medium", "example": "The panda is my favourite animal."},
    {"word": "weather", "zh": "天气", "level": "medium", "example": "The weather is sunny today."},
    {"word": "holiday", "zh": "假期", "level": "medium", "example": "We visit grandma during the holiday."},
    {"word": "question", "zh": "问题", "level": "medium", "example": "May I ask a question?"},
    {"word": "important", "zh": "重要的", "level": "medium", "example": "Sleep is important for us."},
    {"word": "different", "zh": "不同的", "level": "medium", "example": "We have different hobbies."},
    {"word": "practice", "zh": "练习", "level": "medium", "example": "Practice makes perfect."},
    {"word": "environment", "zh": "环境", "level": "hard", "example": "We should protect the environment."},
    {"word": "information", "zh": "信息", "level": "hard", "example": "This book gives useful information."},
    {"word": "communicate", "zh": "交流", "level": "hard", "example": "We communicate with our friends."},
    {"word": "confidence", "zh": "信心", "level": "hard", "example": "Practice builds confidence."},
)
