const pluralRules = new Intl.PluralRules("ru-RU");

const channelForms: Partial<Record<Intl.LDMLPluralRule, string>> = {
    one: "канал",
    few: "канала",
    many: "каналов",
};

/**
 * Возвращает слово «канал» в форме, согласованной с числом.
 * Само число в результат не входит.
 *
 * @param count - количество каналов
 * @returns «канал», «канала» или «каналов»
 *
 * @example
 * getChannelWord(1);  // "канал"
 * getChannelWord(3);  // "канала"
 * getChannelWord(11); // "каналов"
 * getChannelWord(21); // "канал"
 */
export const getChannelWord = (count: number): string =>
    channelForms[pluralRules.select(count)] ?? "канала";