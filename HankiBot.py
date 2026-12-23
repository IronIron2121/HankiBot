#!/usr/bin/env python3
"""
Chinese Anki Bot - CLI for creating Anki cards from Chinese words
"""

import click
import uuid
import requests
import html
import re
import os
import glob
import traceback
from urllib.parse import quote
from openai import OpenAI
import edge_tts

try:
    import config as user_config
    from config import DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL, DEFAULT_EXAMPLES_COUNT, DEFAULT_PROMPT
except ImportError:
    print("Error: config.py file not found!")
    print("Please create a config.py file with your API keys.")
    print("See config.example.py for the required format.")
    exit(1)

# Audio settings - optional in config.py, these are the defaults.
# The word is recorded once in every voice; example sentences rotate through them.
TTS_VOICES = getattr(user_config, 'TTS_VOICES', [
    'zh-CN-XiaoxiaoNeural',  # female, warm
    'zh-CN-YunyangNeural',   # male, clear/newsreader
    'zh-CN-XiaoyiNeural',    # female, lively
])
TTS_EXAMPLES = getattr(user_config, 'TTS_EXAMPLES', True)
TTS_RATE = getattr(user_config, 'TTS_RATE', '-25%')  # speaking speed; '+0%' is normal

# Initialize OpenAI client
client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_BASE_URL)

# Fewest example sentences to ask for when specific meanings are chosen
MIN_EXAMPLES = 3

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
}

def build_examples_request(word, senses=None):
    """Build the user message for DeepSeek: just the word, or the word plus the
    meanings that the examples must cover"""
    if not senses:
        return word

    count = max(MIN_EXAMPLES, DEFAULT_EXAMPLES_COUNT, len(senses))
    meanings = '\n'.join(
        f"{i}. {numbered_to_tone_marks(sense.get('pinyin') or '')} - "
        f"{clean_definition(sense.get('definition')) or sense_text(sense)}"
        for i, sense in enumerate(senses, start=1)
    )
    return (
        f"{word}\n\n"
        f"Write exactly {count} examples in total. This replaces the number of examples given in your rules.\n"
        f"Use {word} only with the meanings below. Use every meaning at least once, in this order, "
        f"and use the pronunciation shown for each:\n{meanings}\n\n"
        "Keep to the HTML format exactly. Do not number the examples or name the meaning being used."
    )


def generate_examples_with_deepseek(word, senses=None):
    """Generate example sentences using DeepSeek API, for specific meanings if given"""
    if not DEEPSEEK_API_KEY or DEEPSEEK_API_KEY.startswith("your_"):
        click.echo("DeepSeek API key not configured")
        return "[example not available - no API key]"

    print("\nGenerating examples with DeepSeek...")

    try:
        response = client.chat.completions.create(
            model="deepseek-chat",
            messages=[
                DEFAULT_PROMPT,
                {"role": "user", "content": build_examples_request(word, senses)}
            ],
            stream=False
        )
    except Exception as e:
        click.echo(f"DeepSeek request failed: {e}", err=True)
        return "[examples not available - API error]"

    examples = response.choices[0].message.content
    
    #print(DEFAULT_PROMPT)
    return examples


DONG_API_URL = "https://www.dong-chinese.com/api/dictionary/entry/{}"

TONE_MARKS = {
    'a': 'āáǎà', 'e': 'ēéěè', 'i': 'īíǐì',
    'o': 'ōóǒò', 'u': 'ūúǔù', 'ü': 'ǖǘǚǜ',
}


def fetch_dong_entry(word):
    """Fetch the raw JSON entry for a word or character from the Dong Chinese API.
    Returns None if the word isn't in the dictionary or the request fails."""
    url = DONG_API_URL.format(quote(word))
    try:
        response = requests.get(url, headers=HEADERS, timeout=10)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as e:
        click.echo(f"Error fetching Dong Chinese data for {word}: {e}", err=True)
        return None


def _mark_syllable(syllable):
    """Convert one numbered pinyin syllable (e.g. 'hao3', 'lu:4') to tone-mark form"""
    syllable = syllable.replace('u:', 'ü').replace('U:', 'Ü').replace('v', 'ü').replace('V', 'Ü')
    match = re.fullmatch(r'([^\d]+)([1-5])?', syllable)
    if not match:
        return syllable
    letters, tone = match.group(1), int(match.group(2) or 5)
    if tone == 5:
        return letters

    lower = letters.lower()
    if 'a' in lower:
        index = lower.index('a')
    elif 'e' in lower:
        index = lower.index('e')
    elif 'ou' in lower:
        index = lower.index('o')
    else:
        vowel_positions = [i for i, ch in enumerate(lower) if ch in TONE_MARKS]
        if not vowel_positions:
            return letters
        index = vowel_positions[-1]

    marked = TONE_MARKS[lower[index]][tone - 1]
    if letters[index].isupper():
        marked = marked.upper()
    return letters[:index] + marked + letters[index + 1:]


def numbered_to_tone_marks(pinyin):
    """Convert numbered pinyin ('nai3 nai5') to joined tone-mark pinyin ('nǎinai')"""
    return ''.join(_mark_syllable(s) for s in pinyin.split())


def clean_definition(text):
    """Replace Dong Chinese cross-reference markup [[简|繁|pinyin]] with just the simplified word"""
    return re.sub(r'\[\[([^|\]]+)\|[^\]]*\]\]', r'\1', text or '')


# Dong Chinese part-of-speech tags
POS_NAMES = {
    'NOUN': 'noun', 'VERB': 'verb', 'ADJ': 'adjective', 'ADV': 'adverb',
    'MW': 'measure word', 'PRON': 'pronoun', 'DET': 'determiner',
    'PREP': 'preposition', 'CONJ': 'conjunction', 'PART': 'particle',
    'INTJ': 'interjection', 'NUM': 'numeral', 'AUX': 'auxiliary',
    'PROPN': 'proper noun', 'AFFIX': 'affix',
}


def sense_text(sense):
    """Short text for one meaning. Glosses that are only a label, like [classifier],
    don't explain anything, so the full definition is used for those."""
    gloss = clean_definition(sense.get('gloss')).strip()
    definition = clean_definition(sense.get('definition')).strip()
    if not gloss or re.fullmatch(r'\[[^\]]*\]', gloss):
        return definition or gloss
    return gloss


def format_senses(senses, chosen_senses=None):
    """Meanings grouped by reading. Within a reading, each meaning chosen for the example
    sentences gets its own line, as 'gloss — full definition' with the gloss bold and underlined;
    the others follow on one line, separated by ' · ', showing only their short gloss (or label, like [classifier]).
    Words with more than one reading start each reading's first line with the italic pinyin."""
    chosen_ids = {id(sense) for sense in chosen_senses or []}
    readings = {}  # pinyin -> {(gloss, definition): is it chosen}
    for sense in senses:
        meanings = readings.setdefault(numbered_to_tone_marks(sense.get('pinyin') or ''), {})
        gloss = html.escape(clean_definition(sense.get('gloss')).strip(), quote=False)
        definition = html.escape(clean_definition(sense.get('definition')).strip(), quote=False)
        if definition.lower() == gloss.lower():
            definition = ''
        if not gloss:
            gloss, definition = definition, ''
        if gloss:
            key = (gloss, definition)
            meanings[key] = meanings.get(key, False) or id(sense) in chosen_ids

    lines = {}
    for pinyin, meanings in readings.items():
        chosen = [f"<b><u>{gloss}</u></b> — {definition}" if definition else f"<b><u>{gloss}</u></b>"
                  for (gloss, definition), is_chosen in meanings.items() if is_chosen]
        others = [gloss for (gloss, _), is_chosen in meanings.items() if not is_chosen]
        # Chosen meanings get a line each; the rest share one line. Unchosen meanings
        # can share a gloss, so drop repeats (keeping order).
        others = list(dict.fromkeys(others))
        parts = chosen + ([MEANING_SEPARATOR.join(others)] if others else [])
        if parts:
            lines[pinyin] = '<br>'.join(parts)
    if not lines:
        return ''
    if len(lines) == 1:
        body = next(iter(lines.values()))
    else:
        body = '<br>'.join(f"<i>{pinyin}</i>: {line}" if pinyin else line for pinyin, line in lines.items())
    return f'<div style="{MEANINGS_STYLE}">{body}</div>'


# Not ';' because some glosses contain semicolons themselves ("this; one's own")
MEANING_SEPARATOR = ' · '
# Caps the line length so the meanings wrap into a centred block instead of running edge to edge
MEANINGS_STYLE = "max-width:36em; margin:0 auto"


def preview_meanings(text):
    """Plain-text version of the 英语 field for the terminal preview: one line per reading, no tags."""
    text = re.sub(r'</?(b|u|i|div)\b[^>]*>', '', text.replace('<br>', '\n  '))
    text = html.unescape(text)
    return '\n  ' + text if '\n' in text else text


def choose_senses(senses):
    """List the meanings and ask which ones the examples should cover.
    Returns the chosen senses, or [] for no preference."""
    if len(senses) < 2:
        return []

    several_readings = len({sense.get('pinyin') for sense in senses}) > 1
    click.echo("\nMeanings:")
    for i, sense in enumerate(senses, start=1):
        reading = f"{numbered_to_tone_marks(sense.get('pinyin') or '')}: " if several_readings else ''
        tags = ', '.join(POS_NAMES.get(tag, tag.lower()) for tag in sense.get('posTags') or [])
        click.echo(f"  {i}. {reading}{sense_text(sense)}" + (f" ({tags})" if tags else ''))

    while True:
        answer = click.prompt(
            "Which meanings do you want examples for? (e.g. 1,2 or all; Enter for no preference)",
            default='', show_default=False
        ).strip().lower()
        if not answer:
            return []
        if answer == 'all':
            return list(senses)

        # Chinese input methods type a full-width comma or an enumeration comma
        parts = [part for part in re.split(r'[\s,，、]+', answer) if part]
        if parts and all(part.isdecimal() and 1 <= int(part) <= len(senses) for part in parts):
            return [senses[int(part) - 1] for part in dict.fromkeys(parts)]
        click.echo(f"Please enter numbers from 1 to {len(senses)}, separated by commas.")


def fetch_dong_chinese_data(word):
    """Fetch pinyin, meaning and etymology from Dong Chinese"""
    click.echo(f"Fetching from Dong Chinese: {word}")
    data = fetch_dong_entry(word)
    if data is None:
        click.echo(f"No Dong Chinese data for {word}")
        return {'pinyin': '[not found]', 'meaning': '[not found]', 'etymology': '[not found]', 'senses': []}
    return parse_dong_entry(data, word)


def _syllable_key(syllable, keep_tone=True):
    """Normalise a numbered pinyin syllable for comparing: lower case, one spelling for ü"""
    key = syllable.strip().lower().replace('v', 'u:').replace('ü', 'u:')
    return key if keep_tone else key.rstrip('012345')


def sense_for_syllable(senses, syllable):
    """First sense read as this syllable (e.g. 'wei4'); failing that, the first with the same
    letters ignoring tone (for neutral tones like the second 奶 in 奶奶). None if neither."""
    for keep_tone in (True, False):
        wanted = _syllable_key(syllable, keep_tone)
        for sense in senses:
            if _syllable_key(sense.get('pinyin') or '', keep_tone) == wanted:
                return sense
    return None


def fetch_single_character_data(char, syllable=None):
    """Fetch data for a single character only - no recursion. With a syllable (how the
    character is read in the word, e.g. 'wei4'), the meaning and pinyin come from the first
    sense with that reading, so 为 in 因为 is 'for' rather than its overall gloss 'do'."""
    data = fetch_dong_entry(char)
    if not data or data.get('type') != 'character':
        return None

    character = data.get('character') or {}
    pinyin = ''
    if character.get('pinyinFrequencies'):
        pinyin = character['pinyinFrequencies'][0].get('pinyin', '')
    elif character.get('pinyin'):
        pinyin = character['pinyin'][0]
    meaning = character.get('gloss') or ''

    sense = sense_for_syllable((data.get('wordData') or {}).get('senses') or [], syllable) if syllable else None
    if sense and clean_definition(sense.get('gloss')).strip():
        pinyin = numbered_to_tone_marks(sense.get('pinyin') or '') or pinyin
        meaning = clean_definition(sense.get('gloss')).strip()

    return {
        'char': char,
        'pinyin': pinyin.strip(),
        'meaning': meaning,
        'hint': character.get('hint') or ''
    }


def create_compound_etymology(compound_word, word_pinyin=''):
    """Create etymology breakdown for compound words. word_pinyin is the word's numbered
    pinyin (e.g. 'yin1 wei4'); when it has one syllable per character, each character is
    described by its meaning for that reading."""
    etymology_parts = []
    syllables = word_pinyin.split()
    if len(syllables) != len(compound_word):
        syllables = [None] * len(compound_word)
    
    click.echo(f"Building etymology for compound word: {' + '.join(compound_word)}")
    
    for i, char in enumerate(compound_word):
        click.echo(f"  Looking up character {i+1}/{len(compound_word)}: {char}")
        
        char_data = fetch_single_character_data(char, syllables[i])
        if char_data:
            part = f"{char_data['char']} ({char_data['pinyin']}) - {char_data['meaning']}"
            if char_data['hint']:
                part += f"<br>{char_data['hint']}"
            etymology_parts.append(part)
        else:
            etymology_parts.append(f"{char} - [data not found]")
    
    return "<br><br>".join(etymology_parts)


def parse_dong_entry(data, word):
    """Turn a Dong Chinese API entry into pinyin, meaning (every definition), etymology
    and the raw list of senses"""
    try:
        pinyin = ''
        etymology = ''

        word_data = data.get('wordData') or {}
        senses = word_data.get('senses') or []
        first_sense = senses[0] if senses else {}
        meaning = format_senses(senses)

        if data.get('type') == 'character':
            character = data.get('character') or {}

            if character.get('pinyinFrequencies'):
                pinyin = character['pinyinFrequencies'][0].get('pinyin', '')
            elif character.get('pinyin'):
                pinyin = character['pinyin'][0]
            elif first_sense.get('pinyin'):
                pinyin = numbered_to_tone_marks(first_sense['pinyin'])

            meaning = meaning or character.get('gloss') or ''
            etymology = character.get('hint') or ''

        else:  # 'word'
            if first_sense.get('pinyin'):
                pinyin = numbered_to_tone_marks(first_sense['pinyin'])

            compound_word = word_data.get('simplified') or word
            if len(compound_word) > 1:
                etymology = create_compound_etymology(compound_word, first_sense.get('pinyin') or '')

        return {
            'pinyin': pinyin.strip() or '[not found]',
            'meaning': meaning or '[not found]',
            'etymology': etymology or '[not found]',
            'senses': senses
        }

    except Exception as e:
        click.echo(f"Error parsing Dong Chinese data: {e}")
        click.echo(f"Full error: {traceback.format_exc()}")
        return {'pinyin': '[error]', 'meaning': '[error]', 'etymology': '[error]', 'senses': []}


def find_media_dir():
    """Where to save audio: ANKI_MEDIA_DIR from config, else the only Anki profile's
    collection.media folder, else a local 'media' folder to copy across by hand.
    Returns (path, is_anki_folder)."""
    configured = getattr(user_config, 'ANKI_MEDIA_DIR', None)
    if configured:
        return configured, True

    anki_root = os.path.join(os.environ.get('APPDATA', ''), 'Anki2')
    profiles = glob.glob(os.path.join(anki_root, '*', 'collection.media'))
    if len(profiles) == 1:
        return profiles[0], True

    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'media'), False


MEDIA_DIR, MEDIA_DIR_IS_ANKI = find_media_dir()


def synthesize(text, filename, voice):
    """Generate speech for text with edge-tts and save it to the media folder.
    Returns an Anki [sound:...] tag, or '' if it fails (the card is still created)."""
    try:
        os.makedirs(MEDIA_DIR, exist_ok=True)
        edge_tts.Communicate(text, voice, rate=TTS_RATE).save_sync(os.path.join(MEDIA_DIR, filename))
        return f"[sound:{filename}]"
    except Exception as e:
        click.echo(f"Audio generation failed for {text} ({voice}): {e}", err=True)
        return ""


def generate_word_audio(hanzi, guid):
    """Record the word once in each voice; returns the [sound:...] tags side by side"""
    sounds = [synthesize(hanzi, f"hanki_{guid}_word{i}.mp3", voice)
              for i, voice in enumerate(TTS_VOICES, start=1)]
    return ' '.join(s for s in sounds if s)


def add_example_audio(examples, guid):
    """Add a [sound:...] tag after each bold Chinese sentence in the examples HTML,
    rotating through the voices so each sentence has a different speaker"""
    counter = 0

    def add_sound(match):
        nonlocal counter
        sentence = re.sub(r'<[^>]+>', '', match.group(1)).strip()
        if not sentence:
            return match.group(0)
        voice = TTS_VOICES[counter % len(TTS_VOICES)]
        counter += 1
        sound = synthesize(sentence, f"hanki_{guid}_ex{counter}.mp3", voice)
        return f"{match.group(0)} {sound}" if sound else match.group(0)

    return re.sub(r'<b>(.*?)</b>', add_sound, examples, flags=re.DOTALL)


def create_anki_card(hanzi, dong_data, chosen_senses=None):
    """Create Anki card data - stroke orders will be handled by the card template.
    chosen_senses limits which meanings the example sentences cover."""
    word_type = "Single" if len(hanzi) == 1 else "Compound"
    guid = str(uuid.uuid4()).replace('-', '')[:10]

    examples = generate_examples_with_deepseek(hanzi, chosen_senses)
    click.echo("Generating audio...")
    word_audio = generate_word_audio(hanzi, guid)
    if TTS_EXAMPLES:
        examples = add_example_audio(examples, guid)

    return {
        'guid': guid,
        'note_type': 'Mandarin Learning (Online Stroke Order)',
        'deck': f'Mandarin::Words::{word_type}',
        '汉字': hanzi,
        '拼音': dong_data['pinyin'],
        '发音': word_audio,
        # Rebuilt now that the choice is known, so the chosen meanings are bold
        '英语': format_senses(dong_data['senses'], chosen_senses) if dong_data['senses'] else dong_data['meaning'],
        'Lì zi (Zhōngwén)': examples,
        'Character Explanation': dong_data['etymology'],
        'tags': f'Mandarin::Words::{word_type}'
    }


def display_card(card_data):
    """Display the card data"""
    click.echo("\n" + "="*60)
    click.echo("ANKI CARD")
    click.echo("="*60)
    click.echo(f"汉字: {card_data['汉字']}")
    click.echo(f"拼音: {card_data['拼音']}")
    click.echo(f"发音: {card_data['发音'] or '[no audio]'}")
    click.echo(f"英语: {preview_meanings(card_data['英语'])}")
    click.echo(f"Character Explanation: {card_data['Character Explanation']}")
    click.echo(f"Example: {card_data['Lì zi (Zhōngwén)']}")
    click.echo("Stroke orders: Will be loaded dynamically by card template")


def clean_field(value):
    """Make a value safe for one tab-separated field: newlines become <br>, tabs become spaces"""
    text = str(value)
    text = text.replace('\r\n', '<br>').replace('\n', '<br>').replace('\r', '<br>')
    return text.replace('\t', ' ')


def save_cards(cards):
    """Save cards to Anki import file"""
    header = "#separator:tab\n#html:true\n#guid column:1\n#notetype column:2\n#deck column:3\n#tags column:10\n"
    
    with open("anki_import.txt", 'w', encoding='utf-8') as f:
        f.write(header)
        for card in cards:
            fields = [
                card['guid'], card['note_type'], card['deck'],
                card['汉字'], card['拼音'], card['发音'], card['英语'],
                card['Lì zi (Zhōngwén)'], card['Character Explanation'],
                card['tags']
            ]
            f.write('\t'.join(clean_field(field) for field in fields) + '\n')
    
    return "anki_import.txt"


@click.command()
def main():
    """Chinese Anki Bot - Create Anki cards from Chinese words"""
    click.echo("Welcome to Chinese Anki Bot!")
    click.echo("Stroke orders will be loaded dynamically from the web")
    click.echo("Etymology breakdowns for compound words")
    if MEDIA_DIR_IS_ANKI:
        click.echo(f"Audio will be saved to Anki's media folder: {MEDIA_DIR}")
    else:
        click.echo(f"Couldn't find a single Anki media folder - audio will be saved to {MEDIA_DIR}")
        click.echo("Copy those files into your profile's collection.media folder, or set ANKI_MEDIA_DIR in config.py")
    click.echo("Enter Chinese words to create Anki cards (Ctrl+C to exit)\n")
    
    all_cards = []
    
    while True:
        try:
            word = click.prompt("Enter a Chinese word or character")
            
            # Fetch data from Dong Chinese
            dong_data = fetch_dong_chinese_data(word)
            
            # Pick which meanings the examples should cover
            chosen_senses = choose_senses(dong_data['senses'])

            # Create and display card
            card = create_anki_card(word, dong_data, chosen_senses)
            display_card(card)
            all_cards.append(card)
            
            # Save option
            if click.confirm("\nSave cards and exit?", default=False):
                filename = save_cards(all_cards)
                click.echo(f"Saved {len(all_cards)} card(s) to {filename}")
                click.echo("Stroke orders will load automatically from strokeorder.com")
                break
            
        except (KeyboardInterrupt, click.Abort):  # click prompts turn Ctrl+C into Abort
            if all_cards and click.confirm("\nSave cards before exiting?", default=True):
                filename = save_cards(all_cards)
                click.echo(f"Saved {len(all_cards)} card(s) to {filename}")
            click.echo("\nGoodbye!")
            break
        except Exception as e:
            click.echo(f"\nSomething went wrong with that word: {e}", err=True)
            click.echo(traceback.format_exc(), err=True)
            click.echo(f"Your {len(all_cards)} card(s) so far are kept - try another word.\n")
            continue


if __name__ == "__main__":
    main()