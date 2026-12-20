#!/usr/bin/env python3
"""
Chinese Anki Bot - CLI for creating Anki cards from Chinese words
"""

import click
import uuid
import requests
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

# Initialize OpenAI client
client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_BASE_URL)

# Configuration
config = {
    "DEFINITION_MODE": "SIMPLE",  # or "ADVANCED"
}

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
}

def generate_examples_with_deepseek(word, meaning=None, count=None):
    """Generate example sentences using DeepSeek API"""
    if not DEEPSEEK_API_KEY or DEEPSEEK_API_KEY.startswith("your_"):
        click.echo("DeepSeek API key not configured")
        return "[example not available - no API key]"

    print("\nGenerating examples with DeepSeek...")

    count = count or DEFAULT_EXAMPLES_COUNT

    try:
        response = client.chat.completions.create(
            model="deepseek-chat",
            messages=[
                DEFAULT_PROMPT,
                {"role": "user", "content": word}
            ],
            stream=False
        )
    except Exception as e:
        click.echo(f"DeepSeek request failed: {e}", err=True)
        return "[examples not available - API error]"

    examples = response.choices[0].message.content
    
    print(examples)
    print("With...")
    print(DEFAULT_PROMPT)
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


def fetch_dong_chinese_data(word):
    """Fetch pinyin, meaning and etymology from Dong Chinese"""
    click.echo(f"Fetching from Dong Chinese: {word}")
    data = fetch_dong_entry(word)
    if data is None:
        click.echo(f"No Dong Chinese data for {word}")
        return {'pinyin': '[not found]', 'meaning': '[not found]', 'etymology': '[not found]'}
    return parse_dong_entry(data, word)


def fetch_single_character_data(char):
    """Fetch data for a single character only - no recursion"""
    data = fetch_dong_entry(char)
    if not data or data.get('type') != 'character':
        return None

    character = data.get('character') or {}
    pinyin = ''
    if character.get('pinyinFrequencies'):
        pinyin = character['pinyinFrequencies'][0].get('pinyin', '')
    elif character.get('pinyin'):
        pinyin = character['pinyin'][0]

    return {
        'char': char,
        'pinyin': pinyin.strip(),
        'meaning': character.get('gloss') or '',
        'hint': character.get('hint') or ''
    }


def create_compound_etymology(compound_word):
    """Create etymology breakdown for compound words"""
    etymology_parts = []
    
    click.echo(f"Building etymology for compound word: {' + '.join(compound_word)}")
    
    for i, char in enumerate(compound_word):
        click.echo(f"  Looking up character {i+1}/{len(compound_word)}: {char}")
        
        char_data = fetch_single_character_data(char)
        if char_data:
            part = f"{char_data['char']} ({char_data['pinyin']}) - {char_data['meaning']}"
            if char_data['hint']:
                part += f"<br>{char_data['hint']}"
            etymology_parts.append(part)
        else:
            etymology_parts.append(f"{char} - [data not found]")
    
    return "<br><br>".join(etymology_parts)


def parse_dong_entry(data, word):
    """Turn a Dong Chinese API entry into pinyin, meaning and etymology"""
    try:
        pinyin = ''
        meaning = ''
        etymology = ''

        word_data = data.get('wordData') or {}
        senses = word_data.get('senses') or []
        first_sense = senses[0] if senses else {}

        if data.get('type') == 'character':
            character = data.get('character') or {}

            if character.get('pinyinFrequencies'):
                pinyin = character['pinyinFrequencies'][0].get('pinyin', '')
            elif character.get('pinyin'):
                pinyin = character['pinyin'][0]
            elif first_sense.get('pinyin'):
                pinyin = numbered_to_tone_marks(first_sense['pinyin'])

            meaning = character.get('gloss') or ''
            if not meaning or config['DEFINITION_MODE'] == 'ADVANCED':
                meaning = clean_definition(first_sense.get('definition')) or meaning

            etymology = character.get('hint') or ''

        else:  # 'word'
            if first_sense.get('pinyin'):
                pinyin = numbered_to_tone_marks(first_sense['pinyin'])
            meaning = clean_definition(first_sense.get('definition')) or first_sense.get('gloss', '')

            compound_word = word_data.get('simplified') or word
            if len(compound_word) > 1:
                etymology = create_compound_etymology(compound_word)

        return {
            'pinyin': pinyin.strip() or '[not found]',
            'meaning': meaning or '[not found]',
            'etymology': etymology or '[not found]'
        }

    except Exception as e:
        click.echo(f"Error parsing Dong Chinese data: {e}")
        click.echo(f"Full error: {traceback.format_exc()}")
        return {'pinyin': '[error]', 'meaning': '[error]', 'etymology': '[error]'}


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
        edge_tts.Communicate(text, voice).save_sync(os.path.join(MEDIA_DIR, filename))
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


def create_anki_card(hanzi, dong_data):
    """Create Anki card data - stroke orders will be handled by the card template"""
    word_type = "Single" if len(hanzi) == 1 else "Compound"
    guid = str(uuid.uuid4()).replace('-', '')[:10]

    examples = generate_examples_with_deepseek(hanzi)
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
        '英语': dong_data['meaning'],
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
    click.echo(f"英语: {card_data['英语']}")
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
            
            # Create and display card
            card = create_anki_card(word, dong_data)
            display_card(card)
            all_cards.append(card)
            
            # Save option
            if click.confirm("\nSave cards and exit?", default=False):
                filename = save_cards(all_cards)
                click.echo(f"Saved {len(all_cards)} card(s) to {filename}")
                click.echo("Stroke orders will load automatically from strokeorder.com")
                break
            
        except KeyboardInterrupt:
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