# Model weights in this image

`/app/models/checkpoints` holds the ACE-Step 1.5 model files from the Hugging Face repo
[ACE-Music/Ace-Step1.5](https://huggingface.co/ACE-Music/Ace-Step1.5) (formerly ACE-Step/Ace-Step1.5),
revision `19671f406d603126926c1b7e2adc169acbcade22`, unchanged. `weights-manifest.json` lists every file with its
size and SHA-256.

| Folder | What it is | Licence |
|---|---|---|
| `acestep-v15-turbo` | ACE-Step 1.5 turbo DiT | MIT |
| `acestep-5Hz-lm-1.7B` | ACE-Step 1.5 language model, trained from Qwen3-1.7B | MIT; Qwen3-1.7B is Apache 2.0 |
| `Qwen3-Embedding-0.6B` | Qwen3 text embedding model | Apache 2.0 |
| `vae` and the top-level files | ACE-Step 1.5 audio VAE and configuration | MIT |

- ACE-Step 1.5 is © 2026 ACEStep, released under the MIT licence. Its text is in
  `/app/ACE-Step-1.5/LICENSE` in this image.
- Qwen3-1.7B and Qwen3-Embedding-0.6B are by the Qwen team, Alibaba Cloud, released under the Apache License 2.0.
  Its text is `Apache-2.0.txt` beside this file.
