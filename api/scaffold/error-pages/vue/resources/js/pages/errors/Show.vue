<script setup lang="ts">
import { Head, Link } from '@inertiajs/vue3';
import { Button } from '@/components/ui/button';
import AppLayout from '@/layouts/AppLayout.vue';
import { home } from '@/routes';

defineProps<{
    status: number;
    title: string;
    message: string;
    homeLabel: string;
}>();

defineOptions({
    // The app's own layout needs a user, whom an error page may not have.
    layout: (props: { auth?: { user?: unknown } }) =>
        props.auth?.user ? AppLayout : null,
});
</script>

<template>
    <Head :title="title" />

    <div
        class="flex min-h-[80svh] flex-1 flex-col items-center justify-center gap-2 p-6 text-center"
    >
        <p class="text-sm font-medium text-muted-foreground">{{ status }}</p>
        <h1 class="text-2xl font-semibold">{{ title }}</h1>
        <p class="text-muted-foreground">{{ message }}</p>
        <Button as-child variant="outline" class="mt-4">
            <Link :href="home()">{{ homeLabel }}</Link>
        </Button>
    </div>
</template>
