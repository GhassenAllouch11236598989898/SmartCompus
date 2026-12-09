import FormationDetailView from "../../../components/FormationDetail";

export default async function FormationPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  return <FormationDetailView id={id} />;
}
