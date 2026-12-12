#pragma once
#include <stdint.h>

typedef enum { HAL_OK, HAL_ERROR } HAL_StatusTypeDef;
typedef struct { uint32_t IDR; } GPIO_TypeDef;
extern GPIO_TypeDef test_gpio;
#define GPIOA (&test_gpio)
#define GPIO_PIN_2 4U
#define FLASH_TYPEERASE_PAGES 0U
#define FLASH_TYPEPROGRAM_HALFWORD 0U
typedef struct {
    uint32_t TypeErase, PageAddress, NbPages;
} FLASH_EraseInitTypeDef;

uint32_t HAL_GetTick(void);
HAL_StatusTypeDef HAL_FLASH_Unlock(void);
HAL_StatusTypeDef HAL_FLASH_Lock(void);
HAL_StatusTypeDef HAL_FLASHEx_Erase(FLASH_EraseInitTypeDef *erase, uint32_t *failed_page);
HAL_StatusTypeDef HAL_FLASH_Program(uint32_t type, uint32_t address, uint64_t data);
