import pandas as pd 
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import os
import sys
from tqdm import tqdm
import sqlite3
from contextlib import closing
import re
from pathlib import Path
from rdkit.Chem import AllChem
import yaml

p = Path(__file__).parents[1]
os.chdir(p)


# Loading the parameters from yaml file

if not os.path.exists('../params/user.yml'):
    print('No ../params/user.yml: copy from ../params/template.yml and modify according to your needs')
with open (r'../params/user.yml') as file:    
    params_list_full = yaml.load(file, Loader=yaml.FullLoader)


# Parameters can now be accessed using params_list['level1']['level2'] e.g. params_list['options']['download_gnps_job']

sample_dir_path =os.path.normpath(params_list_full['general']['treated_data_path'])
sql_db_name = params_list_full['chemo-info-fetching']['sql_db_name']
sql_db_path = params_list_full['chemo-info-fetching']['sql_db_path']
sql_path = os.path.join(sql_db_path + sql_db_name)

gnps_id = params_list_full['chemo-info-fetching']['gnps_id']
npclassifier_url = params_list_full['chemo-info-fetching'].get('npclassifier_url', 'https://npclassifier.gnps2.org/classify')

Path(sql_db_path).mkdir(parents=True, exist_ok=True)


""" Functions """

def _build_session(max_retries=3, backoff_factor=1.0):
    retry_cfg = Retry(
        total=max_retries,
        read=max_retries,
        connect=max_retries,
        backoff_factor=backoff_factor,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(['GET'])
    )
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=retry_cfg)
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    return session


session = _build_session()


def wikidata_matches(connectivity_keys):
    keys = sorted(connectivity_keys)
    if any(not re.fullmatch('[A-Z]{14}', key) for key in keys):
        raise ValueError('Expected a 14-letter InChIKey connectivity block')
    rows = []
    batch_size = 100
    for start in range(0, len(keys), batch_size):
        batch = keys[start:start + batch_size]
        literals = ' '.join(f'"{key}"' for key in batch)
        query = f'''
            PREFIX wdt: <http://www.wikidata.org/prop/direct/>
            SELECT DISTINCT ?wd ?ik ?isomeric_smiles WHERE {{
              VALUES ?connectivity {{ {literals} }}
              {{ SELECT ?wd ?ik (SUBSTR(STR(?ik), 1, 14) AS ?connectivity)
                 WHERE {{ ?wd wdt:P235 ?ik }} }}
              OPTIONAL {{ ?wd wdt:P2017 ?isomeric_smiles }}
            }}
        '''
        try:
            response = session.get('https://qlever.dev/api/wikidata', params={'query': query},
                                   headers={'Accept': 'application/sparql-results+json',
                                            'User-Agent': 'ENPKG (https://github.com/enpkg/enpkg_full)'},
                                   timeout=60)
            response.raise_for_status()
            bindings = response.json()['results']['bindings']
            if not isinstance(bindings, list):
                raise ValueError('expected a list of result bindings')
            for binding in bindings:
                entity = binding['wd']['value']
                inchikey = binding['ik']['value']
                if (not re.fullmatch(r'https?://www\.wikidata\.org/entity/Q[1-9][0-9]*', entity)
                        or not re.fullmatch('[A-Z]{14}-[A-Z]{10}-[A-Z]', inchikey)
                        or inchikey[:14] not in batch):
                    raise ValueError(f'unexpected Wikidata match {entity!r}, {inchikey!r}')
                smiles = binding['isomeric_smiles']['value'] if 'isomeric_smiles' in binding else None
                rows.append((inchikey[:14], entity, inchikey, smiles))
        except (requests.RequestException, ValueError, KeyError, TypeError) as error:
            raise RuntimeError(f'Wikidata lookup failed for batch starting with {batch[0]}: {error}') from error
    return pd.DataFrame(rows, columns=['short_inchikey', 'wikidata_id', 'inchikey', 'isomeric_smiles'])


LEGACY_FALLBACK = "wikidata_id = 'no_wikidata_match' AND inchikey = short_inchikey"


def update_sqldb(dataframe, sql_path, fallback_keys):
    with closing(sqlite3.connect(sql_path)) as connection, connection:
        if not fallback_keys:
            dataframe.to_sql('structures_metadata', con=connection, if_exists='append')
            return
        connection.executemany(f'DELETE FROM structures_metadata WHERE short_inchikey = ? AND {LEGACY_FALLBACK}',
                               ((key,) for key in fallback_keys))
        columns = ', '.join(dataframe.columns)
        placeholders = ', '.join('?' for column in dataframe.columns)
        connection.executemany(f'INSERT INTO structures_metadata ({columns}) VALUES ({placeholders})',
                               dataframe.itertuples(index=False, name=None))

def get_NPC(short_ik_smiles_query, db_ik, processed_ik, npc_api = npclassifier_url):
    for sik, smiles in tqdm(short_ik_smiles_query.items(), leave=False):
        if (sik not in processed_ik) & (sik not in db_ik):
            processed_ik[sik] = {}
            processed_ik[sik]['smiles'] = smiles
            url = npc_api + '?smiles=' + smiles
            seperator = "|"
            try:
                response = requests.get(url, timeout=60)
                # The classifier answers 500 to a structure it cannot parse, recorded as unknown below
                if response.status_code != 500:
                    response.raise_for_status()
            except requests.RequestException as error:
                sys.exit(f'NPClassifier at {npc_api} did not answer, no structure metadata written ({error})')
            try:
                data = response.json()
            except ValueError:  
                processed_ik[sik]['npc_pathway'] = 'unknown'
                processed_ik[sik]['npc_superclass'] = 'unknown'
                processed_ik[sik]['npc_class'] = 'unknown'
                continue
                
            if len(data['pathway_results']) > 0:
                joined = seperator.join(data['pathway_results'])
                processed_ik[sik]['npc_pathway'] = joined
            else:
                processed_ik[sik]['npc_pathway'] ='unknown'
                
            if len(data['superclass_results']) > 0:
                joined = seperator.join(data['superclass_results'])
                processed_ik[sik]['npc_superclass'] = joined
            else:
                processed_ik[sik]['npc_superclass'] = 'unknown'
                
            if len(data['class_results']) > 0:
                joined = seperator.join(data['class_results'])
                processed_ik[sik]['npc_class'] = joined
            else:
                processed_ik[sik]['npc_class'] = 'unknown'
    return  processed_ik
    


path = os.path.normpath(sample_dir_path)
samples_dir = [directory for directory in os.listdir(path)]

# Check if sql DB of metadata already exist and load short IK if yes
print('Connecting to SQL DB')
short_ik_in_db = set()
legacy_fallback_keys = set()
if os.path.exists(sql_path):
    with closing(sqlite3.connect(sql_path)) as connection:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='structures_metadata'").fetchone():
            for key, fallback in connection.execute(f'SELECT DISTINCT short_inchikey, {LEGACY_FALLBACK} FROM structures_metadata'):
                (legacy_fallback_keys if fallback else short_ik_in_db).add(key)
            print(f'{len(short_ik_in_db)} resolved connectivity keys in DB')
else:
    print(f'No SQL DB found at {sql_path}')
    
# First load all unique short IK from ISDB annotation as long as their metadata (smiles 2D, NPC classes)
metadata_short_ik = {}
print('Processing ISDB results')
for directory in tqdm(samples_dir):
    isdb_path_pos = os.path.join(path, directory, 'pos', 'isdb', directory  + '_isdb_reweighted_flat_pos.tsv')
    isdb_path_neg = os.path.join(path, directory, 'neg', 'isdb', directory  + '_isdb_reweighted_flat_neg.tsv')
    isdb_annotations_pos = None
    isdb_annotations_neg = None
    try:
        isdb_annotations_pos = pd.read_csv(isdb_path_pos, sep='\t')\
            [['short_inchikey','structure_smiles_2D', 'structure_taxonomy_npclassifier_01pathway', 'structure_taxonomy_npclassifier_02superclass', 'structure_taxonomy_npclassifier_03class']]
    except FileNotFoundError:
        pass
    except NotADirectoryError:
        pass
    try:
        isdb_annotations_neg = pd.read_csv(isdb_path_neg, sep='\t')\
            [['short_inchikey','structure_smiles_2D', 'structure_taxonomy_npclassifier_01pathway', 'structure_taxonomy_npclassifier_02superclass', 'structure_taxonomy_npclassifier_03class']] 
    except FileNotFoundError:
        pass
    except NotADirectoryError:
        pass
        
    if (isdb_annotations_pos is not None) & (isdb_annotations_neg is not None):
        isdb_annotations = pd.concat([isdb_annotations_pos, isdb_annotations_neg])
        del(isdb_annotations_pos, isdb_annotations_neg)
    elif isdb_annotations_pos is not None:
        isdb_annotations = isdb_annotations_pos.copy()
        del(isdb_annotations_pos)
    elif isdb_annotations_neg is not None:
        isdb_annotations = isdb_annotations_neg.copy()
        del(isdb_annotations_neg)
    else:
        continue
        
    isdb_annotations.drop_duplicates(subset=['short_inchikey'], inplace=True)
    short_ik = list(isdb_annotations['short_inchikey'])    
    for sik in short_ik:
        if (sik not in metadata_short_ik) & (sik not in short_ik_in_db):
            row = isdb_annotations[isdb_annotations['short_inchikey'] == sik]
            metadata_short_ik[sik] = {}
            metadata_short_ik[sik]['smiles'] = row['structure_smiles_2D'].values[0]
            metadata_short_ik[sik]['npc_pathway'] = row['structure_taxonomy_npclassifier_01pathway'].values[0]
            metadata_short_ik[sik]['npc_superclass'] = row['structure_taxonomy_npclassifier_02superclass'].values[0]
            metadata_short_ik[sik]['npc_class'] = row['structure_taxonomy_npclassifier_03class'].values[0]

# Add unique IK from GNPS annotations
if gnps_id is not None:
    print('Processing GNPS results')

    gnps_file = os.listdir(os.path.join(path, '002_gnps', gnps_id, 'result_specnets_DB'))[0]
    gnps_annotations_path = os.path.join(path, '002_gnps', gnps_id, 'result_specnets_DB', gnps_file)
    short_ik_smiles_query = {}
    try:
        gnps_annotations = pd.read_csv(gnps_annotations_path, sep='\t', usecols=['Smiles', 'INCHI'])
        #gnps_annotations.dropna(inplace=True, how='any')
        #print(f'GNPS job found with {len(gnps_annotations)} annotations')
        for _, row in gnps_annotations.iterrows():
            if (not pd.isna(row["Smiles"])) & (row["Smiles"] != ' '):
                mol = AllChem.MolFromSmiles(row["Smiles"])
            elif not pd.isna(row["INCHI"]) :
                mol = AllChem.MolFromInchi(row["INCHI"])
            if mol is not None:
                smiles =  AllChem.MolToSmiles(mol)
                ik_2D =  AllChem.MolToInchiKey(mol)[:14]
                short_ik_smiles_query[ik_2D] = smiles
        metadata_short_ik = get_NPC(short_ik_smiles_query = short_ik_smiles_query, db_ik = short_ik_in_db, processed_ik = metadata_short_ik)
    except FileNotFoundError:
        pass
else :
    print('No GNPS job found, skipping this stage.')

# Add unique short IK from Sirius annotations + add NPC metadata
print('Processing Sirius results')

for directory in tqdm(samples_dir):
    for polarity in ('pos', 'neg'):
        workspace = Path(path, directory, polarity, directory + '_WORKSPACE_SIRIUS')
        for filename in ('structure_identifications.tsv', 'compound_identifications.tsv'):
            report = workspace / filename
            if report.is_file():
                annotations = pd.read_csv(report, sep='\t', usecols=['InChIkey2D', 'smiles'])
                annotations = annotations.dropna(subset=['InChIkey2D']).drop_duplicates('InChIkey2D')
                get_NPC(annotations.set_index('InChIkey2D')['smiles'].to_dict(), short_ik_in_db, metadata_short_ik)
     
df_ik_meta = pd.DataFrame.from_dict(metadata_short_ik, orient='index')\
    .reset_index().rename(columns={'index':'short_inchikey'}).fillna('unknown')

print('Getting WD identifiers and formatting results')

if len(df_ik_meta) > 0:
    matches = wikidata_matches(metadata_short_ik)
    df_total = df_ik_meta.merge(matches, on='short_inchikey', how='left')
    df_total['isomeric_smiles'] = df_total['isomeric_smiles'].fillna(df_total['smiles'])
    df_total = df_total.fillna('no_wikidata_match')

    update_sqldb(df_total, sql_path, legacy_fallback_keys.intersection(metadata_short_ik))
