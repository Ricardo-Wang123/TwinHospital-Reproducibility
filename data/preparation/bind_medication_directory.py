"""Bind an existing local cohort to a rebuilt catalogue in a new, immutable directory."""
import argparse
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from sandbox.experiments.linked.contracts import digest, runtime_case
from sandbox.experiments.linked.formulary_search import FILENAME, FormularyDirectory, directory_for_case


def read(path):
    return json.loads(path.read_bytes())


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, separators=(',', ':')) + '\n', encoding='utf-8')


def bind(source, catalogue, destination):
    source, catalogue, destination = map(Path.resolve, (source, catalogue, destination))
    if destination.exists() or destination.is_relative_to(source):
        raise ValueError('Use a new sibling version of the cohort')
    shared = FormularyDirectory(read(catalogue / FILENAME))
    shared.require_mimic_products()
    native = read(catalogue / 'catalog.json')
    if set(native) != set(shared.products) or digest(native) != shared.mapping_hash:
        raise ValueError('The native map and medication directory differ')
    refs = read(source / 'reference.private.json')
    manifest = read(source / 'manifest.json')['cases']
    if set(refs) != {row['case_id'] for row in manifest} or len(manifest) != len(refs):
        raise ValueError('Missing or duplicate cohort case')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as scratch:
        built = Path(scratch) / 'cohort'
        shutil.copytree(source, built)
        for row in manifest:
            cid = row['case_id']
            original = (source / row['path']).resolve()
            if not original.is_relative_to(source):
                raise ValueError('Case outside the frozen source directory')
            case = read(original)
            if case['case_id'] != cid or refs[cid]['runtime_input_hash'] != digest(runtime_case(case)):
                raise ValueError('Case and source reference binding differ')
            directory_for_case(case, original)
            case['formulary_directory'] = shared.descriptor
            save(built / row['path'], case)
            refs[cid]['runtime_input_hash'] = digest(runtime_case(case))
        save(built / 'reference.private.json', refs)
        for name in (FILENAME, 'catalog.json', 'products.sql'):
            shutil.copyfile(catalogue / name, built / name)
        built.rename(destination)
    return shared.descriptor


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('source', 'catalogue', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    print(json.dumps(bind(args.source, args.catalogue, args.output)))
