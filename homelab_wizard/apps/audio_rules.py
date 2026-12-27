"""O idioma do áudio em regras de pontuação do Sonarr e do Radarr (os "custom formats").

Os apps leem o idioma no nome do lançamento e, depois de baixar, nas faixas do arquivo, que muitas vezes
vêm sem etiqueta ou com a etiqueta errada. Se a nota do arquivo ficasse abaixo da nota do nome, o app
baixaria o mesmo lançamento de novo. Por isso:

- todo ponto dado pelo idioma lido também é dado só pelo nome;
- uma recusa exige que o nome diga o idioma, com uma palavra que o próprio app reconhece.
"""

SURE, GUESS, SHARPEST, REJECT = 100, 90, 20, -10000
# A nota em que o app para de procurar coisa melhor. No legendado, a regra só serve para recusar: um arquivo
# dublado que a pessoa já tinha não é trocado por causa dela.
ENOUGH = {"original": REJECT, "dubbed": SURE + SHARPEST}
ORIGINAL = -2  # "idioma original do título", nos dois apps

LANGUAGES = {"pt-BR": ["Portuguese (Brazil)", "Portuguese"], "es-ES": ["Spanish", "Spanish (Latino)"],
             "en-US": ["English"]}
LABELS = {"pt-BR": "Áudio em português", "es-ES": "Audio en español", "en-US": "English audio"}

# Palavras que os dois apps reconhecem no nome (LanguageParser.cs, no código de cada um).
WORDS = {
    "pt-BR": r"portuguese|brazilian|pt[ ._-]?br",
    "es-ES": "spanish|español|castellano|latino|lat",
    "en-US": "english|eng",
    "outros": "french|truefrench|fr|vff?|vf2|vfi|vfq|german|italian|ita|dutch|flemish|danish|swedish|norwegian"
              "|finnish|icelandic|greek|polish|pl|czech|cz|hungarian|hun|hundub|romanian|rodubbed|bulgarian"
              "|slovak|latvian|russian|rus|ukrainian|ukr|hebrew|arabic|turkish|catalan|hindi|malayalam|thai"
              "|vietnamese|chinese|mandarin|cantonese|korean|japanese",
}
ONLY_IN = {  # e as que só um deles reconhece
    "sonarr": {"es-ES": "esp|spa", "en-US": "ing", "outros": "tur"},
    "radarr": {"outros": "fre|fra|ger|jap|kor|tamil|telugu|kannada|bengali|marathi|persian|tagalog"},
}
# Só para pontuar o idioma da pessoa, nunca para recusar: os apps não conhecem estas.
ALSO = {"pt-BR": "portugu[eê]s|por", "es-ES": "espanol|esp|spa", "en-US": "ing"}
DUBBED = {"pt-BR": "dublad[oa]s?", "es-ES": "doblad[oa]s?", "en-US": "dub(bed)?"}

# Antes do ano, do episódio ou da resolução, a palavra faz parte do título ("The Italian Job").
_AFTER = r"(^\[|\b(19|20)\d\d\b|\bs\d\d|\b\d+x\d\d\b|\b\d{3,4}p\b|\bseason\b|\btemporada\b).*"
_SUBS = r"(legend\w*|leg|subs?|subbed|subtit\w*)"
_CODES = r"(\W+[a-z]{2,3})*"  # "ENG FRE Subs"
# "[Grupo] Anime - 01 [ENG][POR-BR]": em nomes de fansub as siglas são das legendas, a não ser que diga
# "dub" sem dizer também "dual".
_NOT_FANSUB = r"^(?!\[((?!.*\bdub)|.*\bdual\b))"


def _spoken(words):
    """Um dos idiomas, dito depois do título e não como idioma das legendas."""
    return rf"{_AFTER}(?<!\bsub\W)(?<!\bsubs\W)\b({words})\b(?!{_CODES}\W*{_SUBS}\b)"


def _others(app, language, *skip):
    """Palavras dos idiomas que não são o da pessoa."""
    app = "radarr" if app == "radarr" else "sonarr"
    return "|".join(words for source in (WORDS, ONLY_IN[app]) for name, words in source.items()
                    if name not in (language, *skip))


def title_patterns(app, language):
    """Expressões sobre o nome do lançamento. `app`: as palavras de recusa dependem dele."""
    own, dubbed = f"{WORDS[language]}|{ALSO[language]}", DUBBED[language]
    subtitles = rf"\b{_SUBS}\W+((em|en|in)\W+)?({own})\b"
    dual = rf"^(?!\[)(?!.*{_AFTER}\b({_others(app, language, 'en-US')})\b).*{_AFTER}\bdual\b(?!-audio)"
    return {
        "dubbed": rf"\b({dubbed})\b|{_AFTER}\b({own})\b",
        # "Dual" costuma ser o original mais a dublagem daqui, mas ninguém garante. Em animes, "Dual-Audio"
        # é japonês e inglês.
        "maybe": {"pt-BR": rf"{_AFTER}\bnacional\b|{dual}", "es-ES": dual, "en-US": rf"{_AFTER}\bdual\b"}[language],
        "subtitles": rf"^(?!.*\b({dubbed}|dual)\b)(\[.*\b({own})\b|.*{subtitles}"
                     rf"|.*\b({own}){_CODES}\W*{_SUBS}\b)",
        "other": rf"{_NOT_FANSUB}.*{_spoken(_others(app, language))}",
        "not_original": rf"{_NOT_FANSUB}(.*{_spoken(_others(app, language))}"
                        rf"|(?!.*\bdual\b)(.*\b({dubbed})\b|(?!.*{subtitles}).*{_spoken(own)}))",
    }


def rules(app, audio, language, ids, resolution):
    """{nome: (pontos, condições)}; cada condição é (rótulo, tipo, valor, negar).

    `ids`: {idioma: número}, que muda de um app para o outro. `resolution`: a melhor aceita.
    """
    title = title_patterns(app, language)
    foreign = [("Sem o idioma original", "Language", ORIGINAL, True)]
    if audio == "original":
        # O perfil do Radarr já exige o idioma original; o do Sonarr não tem esse campo.
        return {} if app == "radarr" else {
            "Sem o áudio original": (REJECT, [("O nome diz", "ReleaseTitle", title["not_original"], False), *foreign])}
    label, spoken = LABELS[language], LANGUAGES[language]
    unread = [(f"Faixas não são {name}", "Language", ids[name], True) for name in spoken]
    audible = ("Não é só a legenda", "ReleaseTitle", title["subtitles"], True)
    return {
        label: (SURE, [*((name, "Language", ids[name], False) for name in spoken), audible]),
        f"{label}, pelo nome": (SURE, [("O nome diz", "ReleaseTitle", title["dubbed"], False), audible, *unread]),
        f"{label}, provável": (GUESS, [("O nome sugere", "ReleaseTitle", title["maybe"], False),
                                       ("O nome não confirma", "ReleaseTitle", title["dubbed"], True), *unread]),
        "Outro idioma": (REJECT, [("O nome diz", "ReleaseTitle", title["other"], False), *foreign, *unread]),
        f"Resolução {resolution}p": (SHARPEST, [(f"{resolution}p", "Resolution", resolution, False)]),
    }
