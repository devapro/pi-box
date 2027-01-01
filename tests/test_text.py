import pytest

from pibox_voice.voice.text import MAX_CHARS, SentenceSplitter, clean, cut_notice, is_stop


def split(text, size=3):
    splitter, result = SentenceSplitter(), []
    for start in range(0, len(text), size):
        result += splitter.feed(text[start:start + size])
    return result + splitter.flush()


@pytest.mark.parametrize("size", [1, 3, 1000])
def test_sentences_do_not_depend_on_chunking(size):
    text = "Сегодня в Москве солнечно. Днём будет около пяти градусов! Взять зонт? Нет, не нужно."
    assert split(text, size) == ["Сегодня в Москве солнечно.", "Днём будет около пяти градусов!",
                                 "Взять зонт? Нет, не нужно."]


def test_sentence_is_ready_before_the_answer_ends():
    splitter = SentenceSplitter()
    assert splitter.feed("Первое предложение готово. Вто") == ["Первое предложение готово."]
    assert splitter.feed("рое") == []


def test_abbreviations_and_decimals():
    assert split("Это было в 1961 г. на космодроме, т. е. давно. Высота 3.5 км.") == [
        "Это было в 1961 г. на космодроме, т. е. давно.", "Высота 3.5 км."]
    assert split("Роман написал Л. Н. Толстой в 1869 году.") == ["Роман написал Л. Н. Толстой в 1869 году."]


def test_other_languages():
    assert split("Mr. Smith met Dr. Jones yesterday. They talked.") == ["Mr. Smith met Dr. Jones yesterday.", "They talked."]
    assert split("今天天气很好，阳光明媚，气温适宜。明天可能会下雨，请记得带伞。", 1) == [
        "今天天气很好，阳光明媚，气温适宜。", "明天可能会下雨，请记得带伞。"]
    assert "слишком длинный" in cut_notice("Это ответ.") and "too long" in cut_notice("This is the answer.")


def test_newline_ends_a_short_remark():
    assert SentenceSplitter().feed("Ищу\n") == ["Ищу"]


def test_long_text_without_punctuation_is_cut():
    parts = split("слово " * 200)
    assert all(len(part) <= MAX_CHARS for part in parts)
    assert " ".join(parts).split() == ["слово"] * 200


def test_markdown_urls_and_emoji_are_removed():
    assert clean("## Итог\n- **Важно**: смотри [сайт](https://x.ru/a?b=1) 😀") == "Итог Важно: смотри сайт"
    assert clean("Адрес https://example.com/path и `код`") == "Адрес и код"
    assert "https" not in " ".join(split("Источник: https://example.com/a.b?c=d. Вот так вот."))


def test_nothing_to_say():
    assert split("*** --- 😀\n\n```\n```") == []


@pytest.mark.parametrize("text", [
    "Стоп.", "стоп", "Стоп, стоп, стоп!", "Всё, хватит.", "Остановись, пожалуйста", "Джарвис, стоп!", "Стой",
    "Замолчи", "Хватит говорить.", "Перестань", "Stop.", "Stop it, please", "Hey Jarvis, stop!", "Be quiet."])
def test_request_to_stop(text):
    assert is_stop(text)


@pytest.mark.parametrize("text", [
    "Выключи радио", "Останови радио", "Стоп радио", "Стоп, выключи свет", "Останови музыку", "Хватит музыки",
    "Выключи", "Пауза", "Останови таймер", "Останови шторы", "Не останавливайся", "Включи песню Стоп", "Что значит стоп?",
    "Стоп-кран это что?", "Мне хватит двух яиц?", "Всё", "Спасибо", "Отмена", "Нет", "Stop the music",
    "Turn off the radio", "Stop the timer", "Don't stop", "Play Don't Stop Me Now", "", "..."])
def test_ordinary_requests_are_not_a_stop(text):
    assert not is_stop(text)
