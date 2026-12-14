# Third-party notices

My News Station's own code is MIT licensed (see [LICENSE](LICENSE)). The speech
engine downloads or bundles the following third-party material. The container
image carries this file and the Apache 2.0 licence text in `/app/licenses/`.

## Phonon 31M English (speech model)

- What: the `gradium/phonon-31m-en` text-to-speech model, full-precision
  (`model.safetensors`, f32) with its config and tokenizer. Phonon builds on
  Kyutai's Pocket TTS and the Mimi codec (per the model card).
- By: Gradium.
- Licence: Apache License 2.0 (per the model card), text in
  [licenses/Apache-2.0.txt](licenses/Apache-2.0.txt).
- Source: <https://huggingface.co/gradium/phonon-31m-en>
- Pocket TTS and Mimi (Kyutai): <https://github.com/kyutai-labs/pocket-tts>.
  Their own licences are set by Kyutai; read them there rather than here.
- Changes: none. The files are downloaded unmodified at image build time and
  read from the image at run time. The audio is encoded to MP3 for playback.

## Phonon voices (voice embeddings)

- What: the voice embeddings Freya, Maeve, Pippa, Imogen, Lottie, Bryony,
  Elodie-Rose, Alfie, Hugh, Edwin, Spencer, Toby and Teddy (about 0.25 MB
  each), from the `gradium/phonon-voices` set.
- By: Gradium.
- Licence: Apache License 2.0 (per the dataset card), text in
  [licenses/Apache-2.0.txt](licenses/Apache-2.0.txt).
- Source: <https://huggingface.co/gradium/phonon-voices>
- Changes: none.

## ptts (Python package, runtime for Phonon)

- What: `ptts` 0.8.5, a native extension that runs Phonon on the CPU.
- By: Laurent Mazare, Gradium.
- Licence: MIT OR Apache-2.0 (package metadata); the licence files ship inside
  the installed package's `dist-info/licenses` directory.
- Source: <https://github.com/gradium-ai/xn-ptts>, <https://pypi.org/project/ptts/>

## edge-tts (optional engine)

- What: `edge-tts` 7.4.2 or later, a client for Microsoft Edge's online
  read-aloud voices. Only used when the `edge` engine is selected.
- Licence: LGPL-3.0-only AND MIT (package metadata).
- Source: <https://github.com/rany2/edge-tts>
- The voices themselves are a Microsoft online service, not part of this
  project; their use is governed by Microsoft's terms.

## Apache 2.0 notice

The Apache 2.0 licensed material above is redistributed (inside the container
image) under the terms of the Apache License, Version 2.0, a copy of which is
in [licenses/Apache-2.0.txt](licenses/Apache-2.0.txt). It is provided "AS IS",
without warranties or conditions of any kind.
