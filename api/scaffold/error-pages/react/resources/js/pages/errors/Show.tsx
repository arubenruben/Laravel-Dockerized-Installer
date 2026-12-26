import { Head, Link } from '@inertiajs/react';
import { Button } from '@/components/ui/button';
import AppLayout from '@/layouts/app-layout';
import { home } from '@/routes';

type Props = {
    status: number;
    title: string;
    message: string;
    homeLabel: string;
};

export default function ErrorPage({
    status,
    title,
    message,
    homeLabel,
}: Props) {
    return (
        <>
            <Head title={title} />
            <div className="flex min-h-[80svh] flex-1 flex-col items-center justify-center gap-2 p-6 text-center">
                <p className="text-sm font-medium text-muted-foreground">
                    {status}
                </p>
                <h1 className="text-2xl font-semibold">{title}</h1>
                <p className="text-muted-foreground">{message}</p>
                <Button asChild variant="outline" className="mt-4">
                    <Link href={home()}>{homeLabel}</Link>
                </Button>
            </div>
        </>
    );
}

// The app's own layout needs a user, whom an error page may not have.
ErrorPage.layout = (props: { auth?: { user?: unknown } }) =>
    props.auth?.user ? AppLayout : null;
