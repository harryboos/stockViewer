import { createBackendHandler } from '@/lib/backend';

const handler = createBackendHandler('/api/screener/presets');

export const GET = handler;
export const POST = handler;
export const DELETE = handler;
