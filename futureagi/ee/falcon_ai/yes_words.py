"""The words a typed yes may consist of. How they may stand together, see ``read_reply``.

A word with a second meaning is not here ("fine then", "my bad", "correct it", "drop
it"): whoever writes it is asked once more, and has the buttons.
"""

from __future__ import annotations

import re
import unicodedata

# What a phrase does in a reply.
YES, GO, PLEASE, LEAD, JOIN, TAIL = "yes", "go", "please", "lead", "join", "tail"
FINE, MAY, AGREE = "fine", "may", "agree"

# Phrases are separated by "|", without accents and apostrophes.
_PHRASES = {
    # Agreement.
    YES: """
yes|y|go|sorry yes|sorry for the wait yes|ya|yea|yeah|yeh|yep|yup|yessir|yes sir|hell yes|aye|ok|okay|okey|oki|k|kk|sure|sure thing
|alright|all right|exactly|indeed|absolutely|definitely|certainly|totally|of course|for sure
|by all means|you bet|affirmative|agreed|i agree|we agree|i do|confirmed
|its confirmed|its approved|that is approved|accepted|i accept
|permission granted|you have my ok|you have my permission|you have my approval|lgtm|sounds good
|sounds great|sounds right|sounds perfect|sounds good to me|looks good|looks good to me
|looks great|good to go|its a yes|thats a yes|that is a yes|my answer is yes|the answer is yes
|that works|works for me|that works for me|fine by me|fine with me|ok with me|okay with me
|ok fine|okay fine|yes fine|yeah fine|yes thats fine|thats right|that is right|thats correct
|that is correct|yes correct|thats what i want|yes i want this|i am sure|im sure|we are sure
|i am certain|im certain|yes lets|i accept the cost|the cost is fine|the cost is ok|i am absolutely sure|im absolutely sure|i said yes|i already said yes
|si|claro|claro que si|por supuesto|vale|de acuerdo|adelante|confirmo|confirmado|apruebo|aprobado
|oui|ouais|daccord|bien sur|je confirme|je valide|cest daccord
|ja|jawohl|ja klar|klar|gerne|genau|einverstanden|in ordnung|bestatigt|ich bestatige|genehmigt
|sim|com certeza|pode|confirmado|aprovado|certo|certamente|va bene|confermo|confermato|approvato
|jazeker|zeker|akkoord|is goed|bevestigd|goedgekeurd
|haan|haan ji|ji haan|ji|theek hai|thik hai|bilkul|zaroor|manzoor
|हाँ|हां|जी|जी हाँ|जी हां|ठीक है|बिल्कुल|ज़रूर|मंज़ूर
|はい|うん|お願いします|承認します|同意します|もちろん|是|是的|好|好的|可以|同意|确认|確認|批准|当然|當然
|да|хорошо|конечно|подтверждаю|evet|tamam|onayliyorum|نعم|موافق|네|예|좋아요
|👍|👌|✅|✔|☑|🆗
""",
    # Agreement that may also be about the thing: "approve the dataset" does not say that
    # it may be deleted.
    AGREE: "confirm|i confirm|we confirm|approve|approved|i approve|we approve",
    # Agreement as an order: may stand behind "please" and "then".
    GO: """
go ahead|just go ahead|just do it|just continue|go for it|go on|go on then|go ahead then|do it then|proceed|continue|do it|do this|do that
|do so|please do|you can go ahead|you may go ahead|you can proceed|you may proceed|you can do it
|you can do that
|hazlo|dale|procede|continua|vas y|allez y|fais le|faites le|mach es|mach das|mach weiter|faca isso
|pode fazer|vai em frente|procedi|fallo|vai pure|ga je gang|ga door|doe het|doe maar
|kar do|kardo|kar dijiye|karo|कर दो|कर दीजिए|करें|進めてください|実行してください|続けてください
|继续|繼續|执行|執行|давай|진행해주세요
""",
    # A yes by itself. "Ok, that's fine, thanks" may be a polite no.
    FINE: "thats fine|that is fine",
    # Only before the held action: "you can go" sends somebody away, "just ok" is no yes.
    MAY: "just|you can|you may|i want to|i want you to|i would like to|id like to|we want to",
    PLEASE: """
please|pls|plz|kindly|por favor|sil te plait|sil vous plait|svp|bitte|per favore|alstublieft
|alsjeblieft|कृपया|प्लीज़|请|請|пожалуйста|lutfen
""",
    # Said before a yes. By itself it agrees to nothing.
    LEAD: """
hi|hello|hey|hi there|hello there|good morning|good afternoon|good evening|falcon|oh|ah|hm|hmm
|well|great|good|perfect|excellent|awesome|nice|cool|super|wonderful|right|correct|fine|all good
|looks right|thats ok|that is ok|thanks|thank you|again
|as i said|like i said|as discussed|as agreed|actually
""",
    # Leads on to more: a reply does not end with it.
    JOIN: """
and|so|then|now|um|uh|erm|lets|let us
""",
    # Said behind a yes.
    TAIL: """
thanks|thx|ty|cheers|thank you|thank you very much|thank you so much|thanks a lot|many thanks
|and thanks|and thank you|thanks for checking|and thanks for checking|now|right now|right away|straight away|immediately|permanently|for good
|forever|falcon|great|good|perfect|excellent|awesome|nice|cool|super|wonderful|as discussed
|as agreed|as i said|when you are ready|when youre ready
|gracias|muchas gracias|merci|merci beaucoup|danke|vielen dank|obrigado|obrigada|grazie|dank je
|dank u|bedankt|shukriya|dhanyavaad|धन्यवाद|शुक्रिया|ありがとう|ありがとうございます|谢谢|謝謝
|спасибо|tesekkurler|🙏|🙂|😊|😀|😃|🎉|💯
""",
}

# The held action in other words, by its verb: what also names it, and whole orders in
# other languages. A verb that is not here is only itself.
_DELETE = (
    "delete|remove|erase|get rid of",
    "trash it|wipe it|kill it|borra|borrar|borralo|borrala|elimina|eliminar|eliminalo|eliminala|supprime|supprimer"
    "|supprime le|supprime la|supprimez le|efface|losche|losch|losch es|losche es|loschen"
    "|entferne es|apaga|apagar|apague|exclua|cancellalo|cancellala|verwijder|verwijder het"
    "|delete kar do|delete kardo|delete karo|hata do|हटा दो|हटा दीजिए|डिलीट कर दो|削除して"
    "|削除してください|删除|删掉|刪除|удаляй|удали|sil|삭제해주세요",
)
_CREATE = (
    "create|add|make|build",
    "crealo|creala|cree le|erstelle es|cria|crie|maak het|bana do|作成してください|创建|創建",
)
_UPDATE = (
    "update|save|apply",
    "actualizalo|guardalo|enregistre|speichere es|salva|salvalo|更新してください|保存",
)
_SEND = (
    "send|post|share",
    "envialo|enviala|mandalo|envoie le|schick es|sende es|envia|envie|invialo|verstuur het"
    "|bhej do|भेज दो|送ってください|送信してください|发送|發送",
)
_RUN = (
    "run|start|launch|execute",
    "ejecutalo|lance le|starte es|executa|execute|avvialo|chala do|चला दो|开始|開始|运行|運行",
)
SAME_ACTION = {
    **dict.fromkeys("delete remove erase".split(), _DELETE),
    **dict.fromkeys("create add make build generate".split(), _CREATE),
    **dict.fromkeys("update edit save set change replace".split(), _UPDATE),
    **dict.fromkeys("send post share".split(), _SEND),
    **dict.fromkeys("run launch start execute evaluate rerun".split(), _RUN),
}
SAME_THING = {
    "eval": "evaluation",
    "email": "mail",
    "mail": "email",
    "issue": "ticket",
    "ticket": "issue",
    "dataset": "data set",
}
ACTION_NOUNS = {
    "delete": "deletion|removal|delete",
    "remove": "removal|deletion",
    "run": "run",
}

_SAYS_NO = frozenset(
    "no not non nein nicht nie never none nope nothing dont doesnt isnt cant cannot wont stop"
    " wait hold cancel abort halt deny reject refuse skip keep leave stay only but except"
    " without instead other another wrong unless until after before later soon today tonight"
    " tomorrow minute minutes hour hours day days week weeks month months first last next"
    " half some if when maybe enough".split()
)
# Names that say when, how much or how: "yes, Monday" may be a wish for Monday.
_WHEN_AND_HOW = frozenset(
    "monday tuesday wednesday thursday friday saturday sunday mon tue tues wed thu thur thurs"
    " fri sat sun weekend january february march april may june july august september october"
    " november december jan feb mar apr jun jul aug sep sept oct nov dec spring summer autumn"
    " winter morning noon afternoon evening night midnight second seconds year years quarter"
    " everything everyone everybody anything anyone something somebody all any both each every"
    " many more most less least few several rest once twice again always often one two three"
    " four five six seven eight nine ten eleven twelve twenty hundred thousand million dozen"
    " slow fast quick part top limit max min early mid late end".split()
)
# A name that begins like this goes on with the sentence, or points at something: "at
# 5pm", "my account", "the duplicates".
_GOES_ON = frozenset(
    "at from in on for by to with up the a an my our your his her their its this that these"
    " those all any some every each no neither".split()
)
# Parts of a thing, and what is done to it: "delete the empty rows", "make changes".
_PARTS = frozenset(
    "row rows column columns cell cells change changes file files item items entry entries"
    " line lines".split()
)
_AMOUNT = re.compile(
    r"[^\w\s]{0,20}\d[\d.,:/]{0,40}\s{0,5}[^\W\d]{0,4}\W{0,20}|q[1-4]", re.IGNORECASE
)
# Verbs of other actions. With them a name of plain words is read as a wish.
_ACTIONS = frozenset(
    "accept approve archive ask attach back backup cancel change check clean clear clone close"
    " comment commit compare complete configure connect convert copy correct count deactivate"
    " deploy disable discard download draft drop duplicate edit enable erase evaluate execute"
    " explain export file filter find finish fix forward freeze generate help hide import"
    " invite join launch like link list lock log look mark merge message mode move need notify"
    " open order pause pin plan post preview print promote prove publish purge push query"
    " raise read rebuild refresh release rename replace reply report rerun reset resolve"
    " restore resume retry return review revoke rotate run save scan schedule search see"
    " send set share show sign sort split start submit subscribe summarize switch sync tag"
    " tell test train transfer translate trash try undo unlock update upload use validate"
    " view want watch wipe work write".split()
)

_COMBINING = re.compile("([a-z])[\u0300-\u036f]+")
_DROPPED = re.compile("['\u2019\u2018\u00b4\ufe0f\U0001f3fb-\U0001f3ff]")
_SPACE = frozenset(
    ' \n\r.,!;:-"()\u2013\u2014\u2026\u00ab\u00bb\u201c\u201d\u201e\u00a1_\u3002\u3001'
)
# Written without spaces, so each letter is a word of its own here.
_NO_SPACES = re.compile("[\u3040-\u30ff\u3400-\u9fff]")

Phrase = tuple[str, ...]
# An order and an answer stand at the beginning or at the end of a message. What is
# between them in a long one is pasted, and every rule would read all of it.
MAX_READ = 5_000


def both_ends(text: str) -> str:
    """As much of a message as is read to understand what the person wants."""
    half = MAX_READ // 2
    return text if len(text) <= MAX_READ else f"{text[:half]}\n{text[-half:]}"


def tokens(text: str) -> Phrase:
    """The words of a text. A sign that is no plain punctuation is a word as well."""
    text = unicodedata.normalize("NFKD", text).casefold()
    text = unicodedata.normalize("NFC", _COMBINING.sub(r"\1", text))
    words, word = [], ""
    for char in _DROPPED.sub("", text):
        letter = char.isalnum() or unicodedata.category(char).startswith("M")
        if letter and not _NO_SPACES.match(char):
            word += char
            continue
        if word:
            words.append(word)
            word = ""
        if char not in _SPACE:
            words.append(char)
    return (*words, word) if word else tuple(words)


def phrases(text: str) -> set[Phrase]:
    return {tokens(phrase) for phrase in text.split("|") if phrase.strip()}


# What people say to end a talk, and no word that agrees to something by itself.
THANKS_WORDS = frozenset(
    tokens(
        "thanks thank thx ty cheers danke gracias merci obrigado obrigada grazie"
        " shukriya dhanyavaad dankjewel bedankt arigato 谢谢 ありがとう धन्यवाद"
    )
)
POLITE_WORDS = frozenset(
    tokens(
        "ok okay okey oki k kk alright all right great cool nice perfect good fine super"
        " awesome got it that thats is correct you for the so very much a lot many and"
    )
)


def name_words(name: str) -> list[str]:
    """The words of a tool or argument name: "delete_file" and "deleteFile" alike."""
    return list(tokens(re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)))


# Each phrase and what it may do. "Thanks" stands before a yes or behind it.
WORDS: dict[Phrase, set[str]] = {}
for _kind, _text in _PHRASES.items():
    for _phrase in phrases(_text):
        WORDS.setdefault(_phrase, set()).add(_kind)
_KNOWN = frozenset(word for phrase in WORDS for word in phrase)
# Words that ask, and today, tomorrow, soon and later in the languages above.
_ASKS_OR_WHEN = frozenset(
    tokens(
        "why what who whose which how where"
        " hoy mañana luego después pronto aujourd'hui demain bientôt après tard heute"
        " morgen bald später nachher hoje amanhã depois oggi domani dopo vandaag straks"
        " aaj kal baad bugün yarın sonra сегодня завтра потом позже"
    )
)
_ANSWERS = _SAYS_NO | {
    word
    for phrase, kinds in WORDS.items()
    if kinds & {YES, GO, AGREE} and len(phrase) == 1
    for word in phrase
}


def verb_of(tool_name: str, *, connector: bool = False) -> str:
    """The verb of a tool, or "" where the name of a connector's tool has none or two."""
    words = name_words(tool_name)
    if not connector and words[:1] != ["mcp"]:
        return words[0] if words else ""
    verb = next((w for w in words if w in _ACTIONS or w in SAME_ACTION), "")
    actions = {SAME_ACTION.get(w) for w in words if w in SAME_ACTION}
    return verb if not actions or actions == {SAME_ACTION.get(verb)} else ""


def without_echo(words: Phrase) -> Phrase:
    """ "yesss" as "yes", but no name and no number: only what becomes a known word."""
    shorter = (word.rstrip(word[-1]) + word[-1] for word in words)
    return tuple(
        short if word not in _KNOWN and len(word) > 2 and short in _KNOWN else word
        for word, short in zip(words, shorter, strict=True)
    )


def looks_like_a_name(name: str) -> bool:
    """ "tickets-v2", "#eng", "Costs 2025": with a digit or a sign it is no plain word."""
    letters = any(char.isalpha() for char in name)
    return letters and re.search(r"\d|\S[-_@./]\S|^[#@]", name) is not None


def may_be_said(name: str, *, ordered: bool = False) -> bool:
    """Whether a typed yes may hold this name: none that says yes, no, when, how much or
    how, does something, or reads like the rest of a sentence.

    "Yes, wait" is no yes to deleting a dataset called "wait", and "yes, 5pm" may ask to
    do it at five. ``ordered``: directly behind the verb, where a name in one piece may
    have a verb in it as well, "golden-set".
    """
    name = name.strip()
    in_order = tokens(name)
    words = set(in_order)
    if not words or words & _ANSWERS or _AMOUNT.fullmatch(name):
        return False
    like_a_name = looks_like_a_name(name)
    in_one_piece = like_a_name and re.fullmatch(r"\S+", name) is not None
    if in_one_piece and re.search(r"[\d_@#]", name):
        return True
    if in_order[0] in _GOES_ON or words & _ASKS_OR_WHEN:
        return False
    if in_order[-1] in _PARTS and not like_a_name:
        return False
    when_or_how = {w for w in words if w in _WHEN_AND_HOW or w.endswith("ly")}
    # "churn-march" is a name, "mid-march" a time.
    if when_or_how and (" " in name or words == when_or_how):
        return False
    if ordered:
        # The "a" of "tickets-a" is no word.
        return in_one_piece and not {w for w in words if len(w) > 1} & _KNOWN
    return not words & (_ACTIONS | _KNOWN | {*SAME_ACTION})
