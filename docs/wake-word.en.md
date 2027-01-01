# Wake word

[Русский](wake-word.md) | **English**

## "Hey Jarvis" (default)

This is a ready-made microWakeWord model that puts almost no load on the processor. It was trained on English speech, so say the phrase in English: with a Russian accent it works worse. In a trial with synthesised voices, the English pronunciation was recognised reliably, while the Russian one scored 0.86 against a threshold of 0.97.

If it works poorly, lower the threshold in `.env` and run `./pibox restart`:

```
WAKE_THRESHOLD=0.8
```

The lower the threshold, the more false activations. A value from 0.7 to 0.99 usually fits.

## A Russian word without training: Vosk

```
WAKE_ENGINE=vosk
WAKE_WORD=джарвис
```

Then run `./install.sh`, which downloads the model. Any word or phrase from the Vosk dictionary will do. If the word is not in the dictionary, `./pibox doctor` will say so.

Vosk takes about 200 MB of memory and loads the processor constantly, because the board recognises all speech around it. That speech is not sent anywhere. For permanent use it is better to train your own model.

## Your own microWakeWord model

Train it on a Linux PC, not on the Raspberry Pi. A ready pipeline with an example for the Russian "Джарвис" is in [microwakeword-trainer](https://github.com/interkelstar/microwakeword-trainer). According to its description it needs about 15 GB of space and 8–14 hours on a CPU, less with a GPU. You do not need to record your voice: the samples are synthesised.

```bash
git clone https://github.com/interkelstar/microwakeword-trainer.git
cd microwakeword-trainer
./setup_mww.sh
cp example_ru_jarvis.yaml my_word.yaml    # model_name, target_phrases, negative_phrases
./run_mww.sh --config my_word.yaml
```

This produces two files: `<name>_mww.tflite` and `<name>_mww.json`.

1. Copy both to the `models` folder on the board:

   ```bash
   scp my_word_mww.* pi@raspberrypi.local:pi-box/models/
   ```

2. Point `.env` to the `.json`:

   ```
   WAKE_ENGINE=micro
   WAKE_MODEL=models/my_word_mww.json
   WAKE_THRESHOLD=
   ```

3. Run `./pibox restart`, then `./pibox doctor`. It shows the word from your model.

The files must be next to each other, and the name of the `.tflite` must match the `model` field in the `.json`. A minimal `.json`:

```json
{
  "type": "micro",
  "wake_word": "Джарвис",
  "model": "my_word_mww.tflite",
  "version": 2,
  "micro": {
    "probability_cutoff": 0.9,
    "feature_step_size": 10,
    "sliding_window_size": 10
  }
}
```

### How to choose a word

- Choose a word of three syllables or more, rare in everyday speech. "Джарвис" (Jarvis) is better than "Дом" (house).
- Add similar words to `negative_phrases`.
- If the model often makes mistakes at home, collect recordings of those mistakes and retrain it: in the experience of the pipeline's author, this helps the most.

The Piper voices used for training have different licences. For example, `ruslan` forbids commercial use.
