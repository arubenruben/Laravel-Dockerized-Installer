@props(['status', 'title', 'message'])

{{-- Inside the app's layout for a signed-in user, and in the one of the login page for a guest. --}}
<x-dynamic-component :component="auth()->check() ? 'layouts::app' : 'layouts::auth'" :title="$title">
    <div class="flex min-h-[60vh] flex-col items-center justify-center gap-2 text-center">
        <flux:text>{{ $status }}</flux:text>
        <flux:heading size="xl" level="1">{{ $title }}</flux:heading>
        <flux:text>{{ $message }}</flux:text>
        <flux:button :href="route('home')" class="mt-4">{{ __('Back to the home page') }}</flux:button>
    </div>
</x-dynamic-component>
