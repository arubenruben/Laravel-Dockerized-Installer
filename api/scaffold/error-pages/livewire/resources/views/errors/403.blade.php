<x-error-page status="403" :title="__('Forbidden')" :message="$exception->getMessage() ?: __('You are not allowed to open this page.')" />
