from rest_framework.decorators import api_view
from rest_framework.response import Response

# Create your views here.

@api_view(['GET'])
def health_check(request):
    return Response({
        'status': 'success',
        'message': "ISRA MOBILES API is running!",
        'version': "1.0"
    })

    
