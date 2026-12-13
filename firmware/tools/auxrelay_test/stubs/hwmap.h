#pragma once
#include <cstdint>
namespace hw { static constexpr uint8_t AUX = 3; static constexpr uint8_t RELAYS = 8; inline uint8_t auxRelay(uint8_t j) { return 6 + j; } }
