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
        .BaudRatePrescaler = SPI_BAUDRATEPRESCALER_64,
        .FirstBit = SPI_FIRSTBIT_MSB
    };
    spi_ready = HAL_SPI_Init(&spi) == HAL_OK;
    encoder_init(GPIOA->IDR);
    encoder_ready = true;
}

bool watchdog_reset_detected(void)
{
    bool reset = (RCC->CSR & RCC_CSR_IWDGRSTF) != 0;
    RCC->CSR |= RCC_CSR_RMVF;
    return reset;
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

int temperature_read(unsigned channel, uint16_t *raw_frame)
{
    *raw_frame = 0;
    if (!spi_ready) {
        return TEMP_SPI_ERROR;
    }

    uint8_t dummy[2] = {0};
    uint8_t data[2];
    HAL_GPIO_WritePin(GPIOA, chip_select[channel], GPIO_PIN_RESET);
    HAL_StatusTypeDef result = HAL_SPI_TransmitReceive(&spi, dummy, data, 2, 5);
    HAL_GPIO_WritePin(GPIOA, chip_select[channel], GPIO_PIN_SET);
    if (result != HAL_OK) {
        return TEMP_SPI_ERROR;
    }

    uint16_t frame = ((uint16_t)data[0] << 8) | data[1];
    *raw_frame = frame;
    int quarters = (frame >> 3) & 0x0FFF;
    /* D15 and D1 are fixed, D2 indicates an open thermocouple. */
    if (frame & 0x8002) return TEMP_BAD_FRAME;
    if (frame & 0x0004) return TEMP_OPEN;
    if (quarters == 0) return TEMP_ZERO;
    return quarters;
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

/* ES096 section 2.8.7: transition both I2C lines before resetting I2C1.
 * Also clock out an interrupted byte if the slave is holding SDA low. */
static bool i2c_recover(void)
{
    const uint16_t scl = GPIO_PIN_6;
    const uint16_t sda = GPIO_PIN_7;
    HAL_I2C_DeInit(&i2c);
    HAL_GPIO_WritePin(GPIOB, scl | sda, GPIO_PIN_SET);
    gpio_init(GPIOB, scl | sda, GPIO_MODE_OUTPUT_OD, GPIO_NOPULL);
    HAL_Delay(1);

    for (unsigned pulse = 0; pulse < 9 && !(GPIOB->IDR & sda); ++pulse) {
        HAL_GPIO_WritePin(GPIOB, scl, GPIO_PIN_RESET);
        HAL_Delay(1);
        HAL_GPIO_WritePin(GPIOB, scl, GPIO_PIN_SET);
        HAL_Delay(1);
        if (!(GPIOB->IDR & scl)) return false;
    }
    if ((GPIOB->IDR & (scl | sda)) != (scl | sda)) return false;

    /* Generate START, then STOP, exercising both analog filters. */
    HAL_GPIO_WritePin(GPIOB, sda, GPIO_PIN_RESET);
    HAL_Delay(1);
    if (GPIOB->IDR & sda) {
        HAL_GPIO_WritePin(GPIOB, sda, GPIO_PIN_SET);
        return false;
    }
    HAL_GPIO_WritePin(GPIOB, scl, GPIO_PIN_RESET);
    HAL_Delay(1);
    if (GPIOB->IDR & scl) {
        HAL_GPIO_WritePin(GPIOB, sda, GPIO_PIN_SET);
        return false;
    }
    HAL_GPIO_WritePin(GPIOB, scl, GPIO_PIN_SET);
    HAL_Delay(1);
    if (!(GPIOB->IDR & scl)) {
        HAL_GPIO_WritePin(GPIOB, sda, GPIO_PIN_SET);
        return false;
    }
    HAL_GPIO_WritePin(GPIOB, sda, GPIO_PIN_SET);
    HAL_Delay(1);
    if ((GPIOB->IDR & (scl | sda)) != (scl | sda)) return false;

    gpio_init(GPIOB, scl | sda, GPIO_MODE_AF_OD, GPIO_NOPULL);
    I2C1->CR1 = I2C_CR1_SWRST;
    I2C1->CR1 = 0;
    return true;
}

bool lcd_init(void)
{
    if (!i2c_recover()) return false;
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
    if (!lcd_send(0x06, false) || !lcd_send(0x0C, false)) return false;

    /* CGRAM character 1: centered solid rectangle for the running session. */
    static const uint8_t run_icon[8] = { 0, 31, 31, 31, 31, 31, 31, 0 };
    if (!lcd_send(0x40 | (LCD_RUN_ICON << 3), false)) return false;
    for (unsigned row = 0; row < sizeof run_icon; ++row) {
        if (!lcd_send(run_icon[row], true)) return false;
    }
    return lcd_send(0x80, false);
}

bool lcd_write(unsigned row, unsigned column, char value)
{
    return lcd_send(0x80 | (row ? 0x40 : 0) | column, false)
        && lcd_send((uint8_t)value, true);
}
