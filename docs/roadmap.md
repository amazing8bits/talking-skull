# Roadmap

## Done
- [x] Halloween 2026: radar wake-up and neck tracking, Claude conversation, on-device speech-to-text, syllable-synced jaw, animated eyes
- [x] Original procedurally generated eye artwork ([`tools/eyegen`](../tools/eyegen/))
- [x] Mains power throughout: dropped the battery and buck converters
- [x] **Turn toward whoever is speaking.** The Mac times the delays between the mic array's four mics to find where a voice comes from, matches it to the people the radar sees, and tells the ESP32 who to look at (`FOCUS`). A one-time walk-and-talk calibration lines the mic and radar angles up

## Next
- [ ] **Maker Faire Philadelphia** exhibit
- [ ] **Camera** to see visitors' costumes and comment on them. The challenge is seeing color at night: a low-light color sensor plus warm lighting on the walkway, rather than infrared. Any vision processing should keep nothing: no stored faces or images.
- [ ] **Arms and hands** that gesture while the skull talks, starting with a shoulder actuator built into the skeleton's shoulder joint
- [ ] **Video calls:** appear in a Zoom meeting (using Zoom RTMS to tell who is talking) and on FaceTime
