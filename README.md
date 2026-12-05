# Smart Hydroponic Tower with Greywater Reuse

This was my final-year undergraduate project at SRM Institute of Science and Technology. A vertical hydroponic tower grows leafy greens using filtered household greywater, and an ESP8266 keeps the pH and nutrients in range. The paper was presented at CIMA 2025 and won the Gold medal at SRMIST's 14th Annual Research Day. The research manuscript is currently under review.

![Dashboard](docs/dashboard.png)

## What I did

- Built the original prototype with pH, TDS, temperature, light, level and flow sensors, and a Flutter app (Jalvriksha) that showed live readings through ThingSpeak.
- Rewrote the control software so that it doses nutrients and pH automatically, sends data over MQTT, and only lets greywater into the tank after it passes a turbidity check and a UV lamp.
- Wrote a 30-day simulator of the tower to test the controller without hardware.
- Added simple rules that spot faulty sensors, and compared them with an Isolation Forest.
- Made a Streamlit dashboard for the results.

## Results (from the simulation)

- pH stayed in range 98.8% of the time and nutrients 99.4%.
- All of the top-up water (93 L) came from recycled greywater.
- The tower used about 91% less water than growing lettuce in soil.
- My fault-detection rules caught 99% of the faulty readings. The Isolation Forest caught only 25%.

| Prototype | App |
|---|---|
| ![](docs/prototype_hardware.jpg) | ![](docs/jalvriksha_app.jpg) |

## Tools

ESP8266 (Arduino C++), MQTT, ThingSpeak, Flutter, Python, pandas, scikit-learn, Streamlit, pytest

## How to run

```
pip install -r requirements.txt
python -m hydro.simulator --crop lettuce
python -m pytest
streamlit run dashboard/app.py
```

For the hardware, copy `firmware/esp8266_controller/secrets.example.h` to `secrets.h`, add your Wi-Fi details and flash the sketch with the Arduino IDE.

## Notes

- The results come from the simulator, not from field measurements.
- The soil comparison uses a published value (Barbosa et al., 2015), not something I measured.
- Paper: S. Shivadarshini et al., "Beyond Soil: Sustainable Agriculture with Hydroponics and Greywater", CIMA 2025.
