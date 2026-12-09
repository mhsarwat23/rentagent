"""
Rights Agent for RentAgent.

Answers tenancy questions using retrieval-augmented generation over the
Renters' Rights Act 2025. Retrieved sections carry their commencement status,
so a provision that is enacted but not yet in force is identified as such
rather than presented as current law.

Abstains when no retrieved section is sufficiently similar to the question,
rather than generating an answer from model memory.
"""

from pathlib import Path
import chromadb
from sentence_transformers import SentenceTransformer
import json
import urllib.request

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CHROMA_PATH = PROJECT_ROOT / 'data' / 'processed' / 'chroma'

EMBEDDER = SentenceTransformer('all-MiniLM-L6-v2')
CLIENT = chromadb.PersistentClient(path=str(CHROMA_PATH))
COLLECTION = CLIENT.get_collection('renters_rights_act')

# Distance above which no retrieved section is considered relevant.
# Calibrated against a test set; see notebooks/08_rights_evaluation.ipynb
ABSTENTION_THRESHOLD = 1.25


def retrieve(question, k=3, jurisdiction=None):
    """
    Return the k closest sections with their metadata and distances.

    Chapters 3 to 5 contain parallel discrimination provisions for England,
    Wales and Scotland. Where a jurisdiction is given, retrieval is restricted
    to that jurisdiction and to provisions that are not jurisdiction-specific.
    """
    q_emb = EMBEDDER.encode([question])

    where = None
    if jurisdiction:
        where = {'jurisdiction': {'$in': [jurisdiction, 'UK']}}

    res = COLLECTION.query(query_embeddings=q_emb.tolist(),
                           n_results=k, where=where)

    return [
        {
            'section': m['section'],
            'heading': m['heading'],
            'in_force': m['in_force_now'],
            'partial': m['partial'],
            'commencement': m['commencement'],
            'text': d,
            'distance': dist,
        }
        for d, m, dist in zip(res['documents'][0],
                              res['metadatas'][0],
                              res['distances'][0])
    ]


OLLAMA_URL = 'http://localhost:11434/api/generate'
MODEL = 'llama3.1:8b'


def ask_model(prompt, temperature=0.0, schema=None, return_usage=False):
    """
    Send a prompt to the locally served model.

    Temperature is fixed at zero for reproducibility. When a schema is given,
    Ollama constrains generation so the output is valid JSON conforming to it.
    When return_usage is set, token counts are returned alongside the response.
    """
    body = {
        'model': MODEL,
        'prompt': prompt,
        'stream': False,
        'options': {'temperature': temperature},
    }
    if schema is not None:
        body['format'] = schema

    payload = json.dumps(body).encode('utf-8')
    req = urllib.request.Request(
        OLLAMA_URL, data=payload,
        headers={'Content-Type': 'application/json'},
    )
    with urllib.request.urlopen(req) as resp:
        data = json.loads(resp.read())

    if return_usage:
        return data['response'], {
            'prompt_tokens': data.get('prompt_eval_count', 0),
            'output_tokens': data.get('eval_count', 0),
        }
    return data['response']

def answer(question, k=5, jurisdiction='England'):
    """
    Answer a tenancy question from the Act.

    Retrieval is restricted to England, since Chapters 4 and 5 contain
    parallel provisions for Wales and Scotland which are not applicable to
    the project's scope and compete for retrieval on near-identical wording.
    """
    hits = retrieve(question, k, jurisdiction)

    if not hits or hits[0]['distance'] > ABSTENTION_THRESHOLD:
        return {
            'answered': False,
            'reason': 'No sufficiently relevant provision found',
            'tokens': {'prompt_tokens': 0, 'output_tokens': 0},
            'best_distance': round(hits[0]['distance'], 3) if hits else None,
            'sections': [],
        }

    context = "\n\n---\n\n".join(
        f"Section {h['section']}: {h['heading']}\n"
        f"Status: {'IN FORCE' if h['in_force'] else 'ENACTED BUT NOT YET COMMENCED'}"
        f"{' - PARTIAL COMMENCEMENT, some parts may not yet apply' if h['partial'] else ''}\n"
        f"Commencement: {h['commencement'][:200]}\n\n"
        f"{h['text'][:1500]}"
        for h in hits
    )

    prompt = f"""You are answering a question about the Renters' Rights Act 2025 \
for a tenant in England.

Answer ONLY from the provisions below. Do not use any other knowledge.
If a provision is marked as NOT YET COMMENCED, you must say so explicitly.
If a provision has partial commencement, state that some parts may not yet apply.
Do not speculate about specific commencement dates.
Cite the section number for every statement you make.
If the provisions do not answer the question, say so.

PROVISIONS:
{context}

QUESTION: {question}

ANSWER:"""

    text, usage = ask_model(prompt, return_usage=True)

    return {
        'answered': True,
        'answer': text,
        'tokens': usage,
        'sections': [
            {'section': h['section'], 'heading': h['heading'],
             'in_force': h['in_force'], 'distance': round(h['distance'], 3)}
            for h in hits
        ],
    }


if __name__ == '__main__':
    schema = {
        'type': 'object',
        'properties': {
            'tool': {'type': 'string',
                     'enum': ['predict_rent', 'check_affordability', 'finish']},
            'district': {'type': 'string'},
            'bedrooms': {'type': 'integer'},
            'reasoning': {'type': 'string'},
        },
        'required': ['tool', 'reasoning'],
    }

    out = ask_model(
        "A household wants a 3-bedroom property in SE13. "
        "Which tool should you call first? Respond in JSON.",
        schema=schema,
    )
    print(out)