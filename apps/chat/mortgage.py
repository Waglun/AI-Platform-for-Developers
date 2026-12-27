"""Parse explicit buyer parameters and compare them with demo program limits."""

import re
from decimal import Decimal


QUESTIONS = {
    'down_payment': 'Какую часть стоимости планируете внести сразу, в процентах?',
    'loan': 'На какую сумму кредита рассчитываете?',
    'term': 'На какой срок планируете взять кредит?',
}
NUMBER = r'\d{1,12}(?:[.,]\d{1,2})?'
AMOUNT = rf'(?P<amount>\d{{1,3}}(?: \d{{3}})+|{NUMBER})\s*(?P<scale>млн|миллион\w*|тыс(?:яч\w*)?\.?|руб\w*\.?|₽)?(?:\s*₽)?'
YEARS = r'(?:лет|год(?:а|ов)?)\b'


def parameters(text, pending=None):
    text = ' '.join(text.lower().split())
    values = {}
    down = re.search(rf'\bвзнос\w*\s*(?:(?:будет|составит|теперь|в размере)\s+)?({NUMBER})\s*%', text)
    if not down and pending == 'down_payment':
        down = re.fullmatch(rf'({NUMBER})\s*%[.!]?', text)
    if down:
        percent = Decimal(down[1].replace(',', '.'))
        if 0 <= percent <= 100:
            values['down_payment'] = float(percent)

    loan = re.search(rf'\b(?:сумма\s+кредита|кредит|недостающий\s+остаток|(?:нужно|хочу)\s+занять)\s*(?:(?:на|в размере|теперь)\s+)?{AMOUNT}(?![\d.,])', text)
    if not loan and pending == 'loan':
        loan = re.fullmatch(rf'{AMOUNT}[.!]?', text)
    if loan and not re.match(r'\s*(?:%|лет\b|год)', text[loan.end():]):
        amount = Decimal(loan['amount'].replace(' ', '').replace(',', '.'))
        scale = loan['scale'] or ''
        multiplier = 1_000_000 if scale.startswith(('млн', 'миллион')) else 1_000 if scale.startswith('тыс') else 1
        if amount > 0:
            values['loan'] = float(amount * multiplier)

    term = re.search(rf'\b(?:на\s+|срок\s+(?:в\s+)?)(\d{{1,3}})\s*{YEARS}', text)
    if not term and pending == 'term':
        term = re.fullmatch(rf'(\d{{1,3}})\s*{YEARS}[.!]?', text)
    if term and int(term[1]) > 0:
        values['term'] = int(term[1])
    return values


def recommendation(offers, values, *, calculated_down_payment=False):
    missing = next((key for key in QUESTIONS if key not in values), None)
    reply = []
    candidates = []
    for source in sorted(offers, key=lambda source: source['limits']['rate']):
        limits = source['limits']
        label = f"Вариант под {limits['rate']}%"
        failures = []
        if 'down_payment' in values and values['down_payment'] < limits['down_payment']:
            failures.append(f"нужен взнос от {limits['down_payment']}%")
        if 'loan' in values and not limits['loan_min'] <= values['loan'] <= limits['loan_max']:
            failures.append(f"сумма кредита должна быть от {limits['loan_min'] / 1e6:g} до {limits['loan_max'] / 1e6:g} млн ₽")
        if 'term' in values and not limits['term_min'] <= values['term'] <= limits['term_max']:
            failures.append(f"срок должен быть от {limits['term_min']} до {limits['term_max']} лет")
        if failures:
            reply.append(f"{label} пока не подходит: {', '.join(failures)}.")
            continue
        candidates.append(source)
        reply.append(f"{label} {'подходит по указанным параметрам' if not missing else 'можно рассмотреть'}."
                     + (f" Первый взнос — от {limits['down_payment']}%, кредит — "
                        f"от {limits['loan_min'] / 1e6:g} до {limits['loan_max'] / 1e6:g} млн ₽, "
                        f"срок — от {limits['term_min']} до {limits['term_max']} лет." if not values else ''))

    if missing and values and len(candidates) > 1 and len(candidates) == len(offers):
        rates = ' или '.join(f"{source['limits']['rate']}%" for source in candidates)
        reply = [f'Можно рассмотреть ипотеку под {rates}.']
    if 'down_payment' in values:
        percent = f"{values['down_payment']:g}".replace('.', ',')
        reply.insert(0, (f"При таком кредите первоначальный взнос составит около {percent}%."
                         if calculated_down_payment else f"Вы указали взнос {values['down_payment']:g}%."))
    if candidates and missing:
        reply.append(QUESTIONS[missing])
    elif candidates:
        reply.append('Применимость программы к квартире и решение банка нужно уточнить отдельно.')
    return '\n\n'.join(reply), missing if candidates else None
