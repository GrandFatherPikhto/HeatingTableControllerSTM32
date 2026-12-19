#include "controller.h"
#include "encoder.h"
#include "stm32f1xx_hal.h"
#include <string.h>

#define HEATER_PINS (GPIO_PIN_8 | GPIO_PIN_9 | GPIO_PIN_10 | GPIO_PIN_11)
#ifndef LCD_ADDRESS_7BIT
#define LCD_ADDRESS_7BIT 0x27U
#endif

static const uint16_t chip_select[HEATER_COUNT] = { GPIO_PIN_3, GPIO_PIN_4 };
static const uint16_t output[HEATER_COUNT] = {
    GPIO_PIN_8 | GPIO_PIN_10, GPIO_PIN_9 | GPIO_PIN_11
};
static SPI_HandleTypeDef spi = { .Instance = SPI1 };
static I2C_HandleTypeDef i2c = { .Instance = I2C1 };
static UART_HandleTypeDef uart = { .Instance = USART1 };
static uint8_t serial_buffer[384];
static bool uart_ready;
static uint8_t rx_byte;
static volatile uint8_t rx_buffer[256];
static volatile unsigned rx_head, rx_tail;
static bool spi_ready;
static volatile bool encoder_ready;

static void gpio_init(GPIO_TypeDef *port, uint32_t pins, uint32_t mode, uint32_t pull)
{
    GPIO_InitTypeDef gpio = {
        .Pin = pins, .Mode = mode, .Pull = pull, .Speed = GPIO_SPEED_FREQ_LOW
    };
    HAL_GPIO_Init(port, &gpio);
}

void SysTick_Handler(void)
{
    HAL_IncTick();
    if (encoder_ready) encoder_sample(GPIOA->IDR);
}

void USART1_IRQHandler(void)
{
    HAL_UART_IRQHandler(&uart);
}

void HAL_UART_RxCpltCallback(UART_HandleTypeDef *handle)
{
    if (handle != &uart) return;
    unsigned next = (rx_head + 1) % sizeof rx_buffer;
    if (next != rx_tail) {
        rx_buffer[rx_head] = rx_byte;
        rx_head = next;
    }
    HAL_UART_Receive_IT(&uart, &rx_byte, 1);
}

void HAL_UART_ErrorCallback(UART_HandleTypeDef *handle)
{
    if (handle != &uart) return;
    /* ORE ends the active receive operation; a damaged frame fails its CRC. */
    HAL_UART_Receive_IT(&uart, &rx_byte, 1);
}

static void clock_init(void)
{
    RCC_OscInitTypeDef oscillator = {
        .OscillatorType = RCC_OSCILLATORTYPE_HSE,
        .HSEState = RCC_HSE_ON,
        .PLL.PLLState = RCC_PLL_NONE
    };
    if (HAL_RCC_OscConfig(&oscillator) != HAL_OK) {
        return;
    }

    RCC_ClkInitTypeDef clocks = {
        .ClockType = RCC_CLOCKTYPE_SYSCLK | RCC_CLOCKTYPE_HCLK |
                     RCC_CLOCKTYPE_PCLK1 | RCC_CLOCKTYPE_PCLK2,
        .SYSCLKSource = RCC_SYSCLKSOURCE_HSE,
        .AHBCLKDivider = RCC_SYSCLK_DIV1,
        .APB1CLKDivider = RCC_HCLK_DIV1,
        .APB2CLKDivider = RCC_HCLK_DIV1
    };
    HAL_RCC_ClockConfig(&clocks, FLASH_LATENCY_0);
}

void board_init(void)
{
    __HAL_RCC_GPIOB_CLK_ENABLE();
    HAL_GPIO_WritePin(GPIOB, HEATER_PINS | GPIO_PIN_12 | GPIO_PIN_13, GPIO_PIN_RESET);
    gpio_init(GPIOB, HEATER_PINS | GPIO_PIN_12 | GPIO_PIN_13, GPIO_MODE_OUTPUT_PP, GPIO_NOPULL);
    HAL_Init();
    clock_init();

    __HAL_RCC_GPIOA_CLK_ENABLE();
    __HAL_RCC_SPI1_CLK_ENABLE();
    __HAL_RCC_I2C1_CLK_ENABLE();
    __HAL_RCC_USART1_CLK_ENABLE();
    HAL_GPIO_WritePin(GPIOA, GPIO_PIN_3 | GPIO_PIN_4, GPIO_PIN_SET);
    gpio_init(GPIOA, GPIO_PIN_3 | GPIO_PIN_4, GPIO_MODE_OUTPUT_PP, GPIO_NOPULL);
    gpio_init(GPIOA, GPIO_PIN_0 | GPIO_PIN_1 | GPIO_PIN_2 | GPIO_PIN_6,
              GPIO_MODE_INPUT, GPIO_PULLUP);
    gpio_init(GPIOA, GPIO_PIN_5, GPIO_MODE_AF_PP, GPIO_NOPULL);
    gpio_init(GPIOB, GPIO_PIN_6 | GPIO_PIN_7, GPIO_MODE_AF_OD, GPIO_NOPULL);
    /* J3.2 = PA9 / USART1_TX, J3.4 = PA10 / USART1_RX. */
    gpio_init(GPIOA, GPIO_PIN_9, GPIO_MODE_AF_PP, GPIO_NOPULL);
    gpio_init(GPIOA, GPIO_PIN_10, GPIO_MODE_INPUT, GPIO_PULLUP);

    uart.Init = (UART_InitTypeDef) {
        .BaudRate = 115200, .WordLength = UART_WORDLENGTH_8B,
        .StopBits = UART_STOPBITS_1, .Parity = UART_PARITY_NONE,
        .Mode = UART_MODE_TX_RX, .HwFlowCtl = UART_HWCONTROL_NONE,
        .OverSampling = UART_OVERSAMPLING_16
    };
    uart_ready = HAL_UART_Init(&uart) == HAL_OK;
    if (uart_ready) {
        HAL_NVIC_SetPriority(USART1_IRQn, 3, 0);
        HAL_NVIC_EnableIRQ(USART1_IRQn);
        HAL_UART_Receive_IT(&uart, &rx_byte, 1);
    }

    spi.Init = (SPI_InitTypeDef) {
        .Mode = SPI_MODE_MASTER, .Direction = SPI_DIRECTION_2LINES,
        .DataSize = SPI_DATASIZE_8BIT, .CLKPolarity = SPI_POLARITY_LOW,
        .CLKPhase = SPI_PHASE_1EDGE, .NSS = SPI_NSS_SOFT,
        .BaudRatePrescaler = SPI_BAUDRATEPRESCALER_32,
        .FirstBit = SPI_FIRSTBIT_MSB
    };
    spi_ready = HAL_SPI_Init(&spi) == HAL_OK;
    encoder_init(GPIOA->IDR);
    encoder_ready = true;
}

void watchdog_start(void)
{
    IWDG->KR = 0xCCCC;
    IWDG->KR = 0x5555;
    IWDG->PR = 4;       /* LSI / 64 */
    IWDG->RLR = 625;    /* Approximately one second at 40 kHz. */
    while (IWDG->SR != 0) {}
    watchdog_feed();
}

void watchdog_feed(void)
{
    IWDG->KR = 0xAAAA;
}

void heater_write(unsigned channel, bool on)
{
    HAL_GPIO_WritePin(GPIOB, output[channel], on ? GPIO_PIN_SET : GPIO_PIN_RESET);
}

void buzzer_write(bool on)
{
    HAL_GPIO_WritePin(GPIOB, GPIO_PIN_12 | GPIO_PIN_13, on ? GPIO_PIN_SET : GPIO_PIN_RESET);
}

bool serial_write(const char *data, unsigned length)
{
    if (!uart_ready || length == 0 || length > sizeof serial_buffer
        || uart.gState != HAL_UART_STATE_READY) {
        return false;
    }
    /* The interrupt must keep reading stable storage after this call returns. */
    memcpy(serial_buffer, data, length);
    return HAL_UART_Transmit_IT(&uart, serial_buffer, (uint16_t)length) == HAL_OK;
}

int serial_read(void)
{
    if (rx_tail == rx_head) return -1;
    int byte = rx_buffer[rx_tail];
    rx_tail = (rx_tail + 1) % sizeof rx_buffer;
    return byte;
}

int temperature_read(unsigned channel)
{
    if (!spi_ready) {
        return -1;
    }

    uint8_t dummy[2] = {0};
    uint8_t data[2];
    HAL_GPIO_WritePin(GPIOA, chip_select[channel], GPIO_PIN_RESET);
    HAL_StatusTypeDef result = HAL_SPI_TransmitReceive(&spi, dummy, data, 2, 5);
    HAL_GPIO_WritePin(GPIOA, chip_select[channel], GPIO_PIN_SET);
    if (result != HAL_OK) {
        return -1;
    }

    uint16_t frame = ((uint16_t)data[0] << 8) | data[1];
    int quarters = (frame >> 3) & 0x0FFF;
    /* D15 and D1 are fixed, D2 indicates an open thermocouple. */
    return ((frame & 0x8006) || quarters == 0) ? -1 : quarters;
}

static bool lcd_nibble(uint8_t nibble, bool rs)
{
    /* PCF8574 P0=RS, P1=RW, P2=E, P3=BL, P4..P7=D4..D7. */
    uint8_t data = (nibble & 0xF0) | 0x08 | (rs ? 0x01 : 0);
    uint8_t pulse[] = { data, data | 0x04, data };
    return HAL_I2C_Master_Transmit(&i2c, LCD_ADDRESS_7BIT << 1, pulse, sizeof pulse, 5) == HAL_OK;
}

static bool lcd_send(uint8_t value, bool rs)
{
    return lcd_nibble(value, rs) && lcd_nibble(value << 4, rs);
}

bool lcd_init(void)
{
    i2c.Init = (I2C_InitTypeDef) {
        .ClockSpeed = 100000, .DutyCycle = I2C_DUTYCYCLE_2,
        .AddressingMode = I2C_ADDRESSINGMODE_7BIT
    };
    if (HAL_I2C_Init(&i2c) != HAL_OK) {
        return false;
    }

    HAL_Delay(50);
    if (!lcd_nibble(0x30, false)) return false;
    HAL_Delay(5);
    if (!lcd_nibble(0x30, false)) return false;
    HAL_Delay(1);
    if (!lcd_nibble(0x30, false)) return false;
    HAL_Delay(1);
    if (!lcd_nibble(0x20, false)) return false;
    HAL_Delay(1);
    if (!lcd_send(0x28, false) || !lcd_send(0x08, false) || !lcd_send(0x01, false)) {
        return false;
    }
    HAL_Delay(2);
    return lcd_send(0x06, false) && lcd_send(0x0C, false);
}

bool lcd_write(unsigned row, unsigned column, char value)
{
    return lcd_send(0x80 | (row ? 0x40 : 0) | column, false)
        && lcd_send((uint8_t)value, true);
}
