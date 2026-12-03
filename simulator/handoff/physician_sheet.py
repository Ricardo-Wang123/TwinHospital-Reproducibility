"""Read finalized physician answers only on the evaluation side."""
import json
from io import BytesIO
from pathlib import Path
import re


def verify_directory(directory, path):
    """Verify product IDs and case-sensitive spellings in the actual clinician workbook."""
    from openpyxl import load_workbook
    workbook = load_workbook(path, read_only=True, data_only=False)
    try:
        rows = workbook['院内药品目录'].values
        for header in rows:
            if '目录编码' in header and '目录药名' in header:
                break
        else:
            raise ValueError('No medication directory headers in the clinician workbook')
        sku, name = header.index('目录编码'), header.index('目录药名')
        seen = {}
        for row in rows:
            code, literal = row[sku], row[name]
            if code is None and literal is None:
                continue
            if code in seen:
                raise ValueError('Repeated catalogue product ID in clinician workbook')
            seen[code] = literal
        if seen != {key: item['name'] for key, item in directory.products.items()}:
            raise ValueError('Clinician workbook differs from agent catalogue')
        return {'product_rows': len(seen), 'distinct_names': len(set(seen.values())), **directory.descriptor}
    finally:
        workbook.close()


def read_answers(path, *, content=None, expected_catalogues=()):
    path = Path(path)
    content = path.read_bytes() if content is None else content
    if path.suffix.lower() != '.xlsx':
        return json.loads(content)
    from openpyxl import load_workbook
    workbook = load_workbook(BytesIO(content), read_only=True, data_only=False)
    try:
        if '目录版本' in workbook.sheetnames and expected_catalogues:
            saved = workbook['目录版本']['B2'].value
            if set(expected_catalogues) != {saved}:
                raise ValueError('The returned clinician form names a different catalogue version')
        rows = workbook['最终用药'].values
        for header in rows:
            if '病例编号' in header and '最终用药（填写）' in header:
                break
        else:
            raise ValueError('Missing case ID or final medication column in the clinician workbook')
        key, value = header.index('病例编号'), header.index('最终用药（填写）')
        answers = {}
        for row in rows:
            cid, cell = row[key], row[value]
            if cid is None and cell is None:
                continue
            if not isinstance(cid, str) or not cid.strip() or cid in answers:
                raise ValueError('Invalid or repeated case identifier in the clinician workbook')
            if not isinstance(cell, str) or not cell.strip() or cell.startswith('='):
                raise ValueError(f'No finalized clinician answer for {cid}')
            value_text = cell.strip()
            if value_text == '无需用药':
                answers[cid] = {'medication_names': []}
            elif value_text == '资料不足':
                answers[cid] = {'status': 'insufficient_evidence'}
            elif re.search(r'\b(?:and|or)\b', value_text, re.I):
                # Resolve compound product names against the case's frozen catalogue
                # during evaluation, before interpreting conjunctions or alternatives.
                answers[cid] = {'medication_expression': value_text}
            else:
                names = [n.strip() for n in re.split(r'[\r\n、]+', value_text) if n.strip()]
                if not names:
                    raise ValueError(f'No catalogue name entered for {cid}')
                answers[cid] = {'medication_names': names}
        return answers
    finally:
        workbook.close()


if __name__ == '__main__':
    import argparse
    from sandbox.experiments.linked.formulary_search import FormularyDirectory
    parser = argparse.ArgumentParser(description='Verify clinician workbook and agent catalogue spellings')
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--workbook', type=Path, required=True)
    args = parser.parse_args()
    catalogue = FormularyDirectory(json.loads(args.directory.read_bytes()))
    catalogue.require_mimic_products()
    print(json.dumps(verify_directory(catalogue, args.workbook)))
