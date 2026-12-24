"""model2vec against the installed tokenizers, offline.

embed_texts loads its model from Hugging Face, so nothing else in the suite touches the real library
pair — and tokenizers 1.0 broke model2vec in the daily rebuild while CI stayed green.
"""

import numpy as np
from model2vec import StaticModel
from tokenizers import Tokenizer
from tokenizers.models import WordLevel
from tokenizers.pre_tokenizers import Whitespace

from app.modules.recalls import embeddings


def test_embed_texts_works_with_the_installed_tokenizers(monkeypatch):
    tokenizer = Tokenizer(WordLevel({"[UNK]": 0, "milk": 1, "listeria": 2}, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = Whitespace()
    vectors = np.array([[0.0, 0.0], [3.0, 0.0], [0.0, 2.0]], dtype=np.float32)
    model = StaticModel(vectors, tokenizer)
    monkeypatch.setattr(embeddings, "_load_model", lambda _name: model)

    rows = embeddings.embed_texts(["milk", "listeria"])
    np.testing.assert_allclose(rows, [[1.0, 0.0], [0.0, 1.0]], atol=1e-6)
