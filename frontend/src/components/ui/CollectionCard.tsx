import { Badge, Box, Card, Group, Stack, Text, Title } from "@mantine/core";
import { IconStarFilled } from "@tabler/icons-react";
import type { CollectionWithColor } from "@/types/collection";
import { getChannelWord } from "@/utils/getChannelWord";

/**
 * Карточка коллекции: градиентная обложка с названием и бейджем
 * «Редакция», описание, автор и количество каналов.
 * Растягивается на всю высоту родителя, описание занимает свободное место.
 */
export default function CollectionCard(props: CollectionWithColor) {
    return (
        <Card
            withBorder
            shadow="xs"
            p={0}
            h="100%"
            onClick={props.onClick}
        >
            <Box p="md" h={116} c="white" bg={props.gradient}>
                <Stack justify="space-between" h="100%">
                    {props.editorial ? (
                        <Badge
                            leftSection={<IconStarFilled size={10} />}
                            color="white"
                            variant="filled"
                            c="var(--mantine-color-tgblue-5)"
                            w="fit-content"
                        >
                            Редакция
                        </Badge>
                    ) : (
                        <Box h={24} />
                    )}

                    <Title order={3} c="white">
                        {props.title}
                    </Title>
                </Stack>
            </Box>

            <Stack p="md" gap={10} flex={1}>
                <Text c="dimmed" size="sm" flex={1}>
                    {props.description}
                </Text>

                <Group justify="space-between">
                    <Text size="sm" c="dimmed">
                        {props.author}
                    </Text>

                    <Text fw={600} c="tgblue">
                        {props.channels} {getChannelWord(props.channels)}
                    </Text>
                </Group>
            </Stack>
        </Card>
    );
}